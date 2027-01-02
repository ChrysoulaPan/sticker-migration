#!/usr/bin/env python3
"""Find suspicious checklist labels in every album on stickeristas.gr.

Needs Python 3.8+ only (no packages).

  python stickeristas_audit.py --album https://stickeristas.gr/albums/duck-tales/   # quick test
  python stickeristas_audit.py                                                      # all albums

Outputs:
  stickeristas_issues.csv  one row per suspicious label
  stickeristas_albums.csv  one row per album, including any that could not be read
Results are merged: albums read in this run are replaced, new ones appended, others kept.
Album pages are cached in ./cache. Use --refresh (implied by --album) to download them again.
"""
import argparse, csv, hashlib, re, sys, time, unicodedata, urllib.error, urllib.request
from collections import defaultdict
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin

BASE = "https://stickeristas.gr"
CACHE = Path("cache")


class Blocked(Exception):
    pass


def fetch(url, delay, refresh=False):
    CACHE.mkdir(exist_ok=True)
    path = CACHE / (hashlib.sha1(url.encode()).hexdigest() + ".html")
    if path.exists() and not refresh:
        return path.read_text(encoding="utf-8")
    safe = quote(url, safe=":/%?=&#-_.~")
    req = urllib.request.Request(safe, headers={
        "User-Agent": "Mozilla/5.0 (stickeristas checklist audit)",
        "Accept-Language": "el,en;q=0.8"})
    for attempt in range(4):
        try:
            time.sleep(delay)
            with urllib.request.urlopen(req, timeout=60) as r:
                html = r.read().decode("utf-8", "replace")
            if "<title>Just a moment" in html:
                raise Blocked(url)
            path.write_text(html, encoding="utf-8")
            return html
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 403:
                raise Blocked(url)
            error = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            error = e
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{url}: {error}")


class Tables(HTMLParser):
    """Collect every table as a list of rows of cell texts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self.stack, self.row, self.cell, self.skip = [], [], None, None, 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "table":
            self.stack.append([])
        elif tag == "tr" and self.stack:
            self.row = []
            self.stack[-1].append(self.row)
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
            self.row.append(self.cell)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("td", "th"):
            self.cell = None
        elif tag == "tr":
            self.row = None
        elif tag == "table" and self.stack:
            self.tables.append(self.stack.pop())

    def handle_data(self, data):
        if self.cell is not None and not self.skip:
            self.cell.append(data)


def checklist(html):
    """Return [(code, title, section)] from the album's checklist table(s)."""
    parser = Tables()
    parser.feed(html)
    out = []
    for table in parser.tables:
        rows = [[" ".join("".join(c).split()) for c in r] for r in table]
        for i, row in enumerate(rows):
            if "Τίτλος" in " ".join(row):
                head = row
                t = next(n for n, c in enumerate(head) if "Τίτλος" in c)
                c = next((n for n, h in enumerate(head) if h.startswith("Κωδ")), max(t - 1, 0))
                s = next((n for n, h in enumerate(head) if "Ενότητα" in h), None)
                for r in rows[i + 1:]:
                    if len(r) > max(t, c) and r[c] and len(r[c]) <= 12 and any(ch.isalnum() for ch in r[c]):
                        section = r[s] if s is not None and len(r) > s else ""
                        out.append((r[c], r[t], section))
                break
    return out


NUMBERED = re.compile(r"^(sticker|card|αυτοκόλλητο|κάρτα|χαρτάκι|figurina|figure)\s*(?:no\.?\s*|#\s*)?([0-9A-Za-z]+)$", re.I)


def mixed_script(word):
    scripts = {unicodedata.name(ch, "?").split()[0] for ch in word if ch.isalpha()}
    return len(scripts & {"LATIN", "GREEK", "CYRILLIC"}) > 1


def analyse(rows):
    """Yield (code, label, section, issue, severity, suggested_fix)."""
    series = defaultdict(set)
    for _, label, _ in rows:
        m = re.match(r"^(.*\D)\s+(\d{1,3})$", label)
        if m:
            series[m[1].lower()].add(m[2])
    numbered = sum(bool(NUMBERED.match(label)) for _, label, _ in rows)
    mostly_named = rows and numbered < len(rows) * 0.5

    for code, label, section in rows:
        def hit(issue, severity, fix=""):
            return (code, label, section, issue, severity, fix)

        if not label or label == "-":
            yield hit("empty label", "medium")
            continue
        m = NUMBERED.match(label)
        if m:
            word, num = m[1], m[2]
            if num.lower() != code.lower():
                extra = num[len(code):] if num.lower().startswith(code.lower()) else ""
                if extra.isdigit():
                    yield hit("number suffix", "high", f"{word} {code}")
                elif num.isdigit() and code.isdigit():
                    yield hit("number differs from row code", "medium", f"{word} {code}")
            elif mostly_named:
                yield hit("placeholder instead of a name", "low")
        else:
            glued = re.search(r"([a-zα-ωά-ώϊϋΐΰ]{2}|[)\]\"'’.])(\d{1,4})$", label)
            spaced = re.match(r"^(.*\D)\s+(\d{1,4})$", label)
            if glued:
                yield hit("digits appended to name", "high", label[:glued.start(2)].rstrip())
            elif spaced:
                part_of_series = len(series.get(spaced[1].lower(), ())) > 1
                if part_of_series:
                    yield hit("numbered series (probably intended)", "low")
                elif not re.search(r"(19|20)\d\d$|(no\.?|#)\s*\d+$", label, re.I):
                    yield hit("single trailing number after name", "medium", spaced[1].rstrip())
            elif re.match(r"^\d{1,4}[^\W\d_]{3,}", label) and not re.match(r"^\d+(st|nd|rd|th|ος|η|ο)\b", label, re.I):
                yield hit("digits glued before name", "medium")
            elif label.isdigit() and label != code:
                yield hit("label is a different number", "medium", code)

        if re.search(r"\[[^\]]*\]|\*|==|†|‡|[¹²³⁴]", label):
            yield hit("footnote or markup characters", "medium")
        if "\ufffd" in label or re.search(r"Ã.|Â.|â€|&#?\w+;", label):
            yield hit("broken encoding", "high")
        if any(mixed_script(w) for w in label.split()):
            yield hit("mixed alphabets in one word", "medium")
        if label.count("(") != label.count(")") or label.count("[") != label.count("]"):
            yield hit("unbalanced brackets", "medium")


def album_links(delay, max_pages=100):
    found = {}
    for page in range(1, max_pages + 1):
        url = f"{BASE}/album/" if page == 1 else f"{BASE}/album/page/{page}/"
        html = fetch(url, delay, refresh=True)  # list pages change as albums are added
        if html is None:
            break
        new = 0
        for href in re.findall(r'href=["\']([^"\'#?]*/albums/[^"\'#?]+)["\']', html):
            link = urljoin(BASE, unescape(href))
            if link.startswith(BASE) and link not in found:
                found[link] = True
                new += 1
        print(f"list page {page}: {new} new albums", file=sys.stderr)
        if not new:
            break
    return list(found)


def title_of(html, url):
    m = re.search(r"<title>(.*?)</title>", html, re.S)
    if m:
        return re.split(r"\s+[-–|]\s+(?=[^-–|]*$)", unescape(m[1]).strip())[0]
    return unquote(url.rstrip("/").rsplit("/", 1)[-1])


def read_rows(path):
    """Read a CSV even if Excel re-saved it with ';' or tabs, or in the Greek Windows encoding."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = Path(path).read_text(encoding="cp1253")
    header = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=header.count)
    return list(csv.reader(text.splitlines(keepends=True), delimiter=delimiter))


def info_of(html):
    """(year, total) from the info box of a stickeristas album page."""
    text = " ".join(unescape(re.sub(r"<(script|style).*?</\1>|<[^>]+>", " ", html, flags=re.S)).split())
    year = re.search(r"Χρονιά\s*:\s*(\d{4}(?:\s*[-–/]\s*\d{2,4})?)", text)
    # mixed albums have one line for stickers and one for cards
    totals = dict(re.findall(r"Συνολικ\S+\s+([^\d:]{0,30}):\s*(\d[\d.]*)", text))
    total = str(sum(int(n.replace(".", "")) for n in totals.values())) if totals else ""
    return (year[1] if year else ""), total


def merge_csv(path, header, new_rows, replaced, url_column=1):
    """Replace the rows of the albums in `replaced`, append new albums, keep all others."""
    groups = {}
    if Path(path).exists():
        for row in read_rows(path)[1:]:
            if len(row) > url_column:
                groups.setdefault(row[url_column], []).append(row)
    fresh = defaultdict(list)
    for row in new_rows:
        fresh[row[url_column]].append(row)
    for url in replaced:
        groups[url] = fresh.get(url, [])
    temp = Path(str(path) + ".tmp")
    with open(temp, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        for rows in groups.values():
            writer.writerows(rows)
    try:
        temp.replace(path)
    except PermissionError:
        sys.exit(f"Cannot write {path}. Close it in Excel and run again.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--album", action="append", help="check only this album URL (repeatable)")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    ap.add_argument("--refresh", action="store_true", help="download album pages again instead of using the cache")
    ap.add_argument("--album-file", help="text file with one album URL per line")
    args = ap.parse_args()
    if args.album_file:
        urls = Path(args.album_file).read_text(encoding="utf-8").split()
        args.album = (args.album or []) + urls

    try:
        links = args.album or album_links(args.delay)
    except Blocked as e:
        sys.exit(f"The site refused the request (403 or a bot check): {e}")
    if not links:
        sys.exit("No albums found.")

    known = set()
    if Path("stickeristas_albums.csv").exists():
        known = {r[1] for r in read_rows("stickeristas_albums.csv")[1:] if len(r) > 2 and r[2] == "OK"}
    issues, albums, done = [], [], []

    def save():
        merge_csv("stickeristas_issues.csv",
                  ["album", "url", "code", "label", "section", "issue", "severity", "suggested_fix"], issues, done)
        merge_csv("stickeristas_albums.csv",
                  ["album", "url", "status", "rows", "high", "medium", "low"], albums, done)

    try:
        for n, url in enumerate(links, 1):
            failure = None
            try:
                html = fetch(url, args.delay, args.refresh or bool(args.album))
                if html is None:
                    failure = "NOT FOUND"
                else:
                    title, rows = title_of(html, url), checklist(html)
                    if not rows:
                        failure = "NO CHECKLIST READ"
            except Blocked:
                print("The site started refusing requests. Wait and run again; earlier results are kept.", file=sys.stderr)
                break
            except Exception as e:
                failure = f"ERROR: {e}"
            if failure:
                print(f"[{n}/{len(links)}] {url}: {failure}", file=sys.stderr)
                if url not in known:  # never replace good results with a failure
                    albums.append(["", url, failure, 0, 0, 0, 0])
                    done.append(url)
                continue
            found = list(analyse(rows))
            if any(mixed_script(w) for w in title.split()):
                found.append(("", title, "", "mixed alphabets in album title", "medium", ""))
            count = {s: sum(x[4] == s for x in found) for s in ("high", "medium", "low")}
            issues.extend([title, url, *item] for item in found)
            albums.append([title, url, "OK", len(rows), *count.values()])
            done.append(url)
            print(f"[{n}/{len(links)}] {title}: {len(rows)} rows, {count['high']} high, {count['medium']} medium", file=sys.stderr)
            if len(done) % 25 == 0:
                save()
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
    save()


if __name__ == "__main__":
    main()
