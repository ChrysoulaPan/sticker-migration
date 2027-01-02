#!/usr/bin/env python3
"""Compare flagged stickeristas albums with LastSticker and find fused footnotes.

Keep this next to stickeristas_audit.py, stickeristas_albums.csv and the audit's cache folder.
Needs: pip install beautifulsoup4 playwright  and  playwright install chromium

  python check_footnotes.py --map                 # 1. build laststicker_map.csv, then review it
  python check_footnotes.py --limit 3             # 2. try three albums
  python check_footnotes.py                       # 3. all flagged albums (resumes where it stopped)
  python check_footnotes.py --only jack-london panini_dune "Ski 78"   # just these albums
  python check_footnotes.py --retry               # flagged albums that are not OK yet
  python check_footnotes.py --info-only           # year and totals only, saved in album_info.csv
  python check_footnotes.py --saved saved_pages   # no automation: use pages saved with Ctrl+S

A visible browser window opens. If LastSticker shows a Cloudflare check, solve it yourself there.
"""
import argparse, csv, re, sys, time
from pathlib import Path
from urllib.parse import unquote

from bs4 import BeautifulSoup

import stickeristas_audit as audit

LS = "https://www.laststicker.com/cards/"
MAP = Path("laststicker_map.csv")
LS_CACHE, CLEAN = Path("cache_laststicker"), Path("clean_csv")
ID_IN_URL = re.compile(r"laststicker\.com/cards/(?!s/)([\w\-]+)", re.I)


def read_csv(path):
    rows = audit.read_rows(path)
    return [dict(zip(rows[0], r)) for r in rows[1:]] if rows else []


def write_csv(path, header, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def flagged_albums(path):
    return [a for a in read_csv(path) if int(a["high"] or 0) + int(a["medium"] or 0) > 0]


def build_map(albums):
    old = {r["url"]: r for r in read_csv(MAP)} if MAP.exists() else {}
    out = []
    for a in albums:
        url = a["url"]
        if url in old and old[url]["laststicker_id"]:
            out.append([a["album"], url, old[url]["laststicker_id"], old[url]["source"]])
            continue
        html = audit.fetch(url, 1.0) or ""
        found = ID_IN_URL.search(html)
        if found:
            aid, source = found[1], "link on stickeristas page"
        else:
            slug = unquote(url.rstrip("/").rsplit("/", 1)[-1])
            slug = re.sub(r"-[23]$", "", slug) if not re.search(r"(19|20)\d\d-[23]$", slug) else slug
            slug = re.sub(r"(?<!\d)-|-(?!\d)", "_", slug)
            aid = "panini_" + slug if slug.isascii() else ""
            source = "GUESS - check it" if aid else "FILL IN"
        out.append([a["album"], url, aid, source])
    listed = {r[1] for r in out}  # keep albums that are no longer flagged
    out += [[r["album"], u, r["laststicker_id"], r["source"]] for u, r in old.items() if u not in listed]
    write_csv(MAP, ["album", "url", "laststicker_id", "source"], out)
    unsure = sum(r[3] != "link on stickeristas page" for r in out)
    print(f"Wrote {MAP}: {len(out)} albums, {unsure} to check or fill in.")


def laststicker_info(html):
    """(year, total) from the header of a LastSticker album page."""
    year, totals = "", {}
    big = BeautifulSoup(html, "html.parser").find("p", class_="big_text")
    for span in big.find_all("span") if big else []:
        text = span.get_text(strip=True)
        if "Year:" in text:
            year = text.replace("Year:", "").strip()
        elif text.startswith(("Total stickers:", "Total cards:")):
            totals[text.split(":")[0]] = int(re.sub(r"\D", "", text) or 0)  # mixed albums add up
    return year, str(sum(totals.values())) if totals else ""


def selected(row, wanted):
    """Does this map row match any of the --only values (URL, slug, ID or part of the name)?"""
    url, aid = row["url"].lower(), row["laststicker_id"].lower()
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    return any(w in (url, slug, aid, unquote(slug)) or w in row["album"].lower() for w in wanted)


def parse_laststicker(html):
    """{No.: (title as copied with footnote, clean title, section, type)}"""
    table = BeautifulSoup(html, "html.parser").find("table", id="checklist")
    if not table:
        return {}
    squash = lambda el: " ".join(el.get_text(strip=True).split())
    out = {}
    for row in table.find_all("tr"):
        cols = row.find_all(["td", "th"])
        if len(cols) < 4 or not row.find("td"):
            continue
        raw = squash(cols[1])
        for pz in row.select("div.pz"):  # same rule as app.py
            parent = pz.parent
            (pz if parent.name in ("td", "th", "tr") else parent).decompose()
        no, title, section, kind = (squash(c) for c in cols[:4])
        if no.lower() != "no.":
            out[no] = (raw, title, section, kind)
    return out


def key(text):
    return re.sub(r"\s+", "", text).casefold()


def compare(rows, ls):
    """Yield (code, label, clean title, footnote, verdict, fix) for rows worth reporting."""
    flagged = {f[0] for f in audit.analyse(rows) if f[4] in ("high", "medium")}
    for code, label, _ in rows:
        if code not in ls:
            if code in flagged:
                yield code, label, "", "", "row not on LastSticker - check", ""
            continue
        raw, clean = ls[code][:2]
        foot = raw[len(clean):].strip() if raw.startswith(clean) else ""
        if key(raw) != key(clean) and key(label) == key(raw):
            yield code, label, clean, foot, "FOOTNOTE CONFIRMED", clean
        elif key(label) == key(clean):
            if code in flagged:
                yield code, label, clean, foot, "same on LastSticker - not an error", ""
        elif code in flagged:
            yield code, label, clean, foot, "differs from LastSticker - check", clean


class Stop(Exception):
    pass


def browser_pages(ids, delay):
    """Yield (id, html or None) using one visible browser, so a solved check is reused."""
    from playwright.sync_api import sync_playwright
    LS_CACHE.mkdir(exist_ok=True)
    with sync_playwright() as p:
        ctx = None
        for aid in ids:
            path = LS_CACHE / f"{aid}.html"
            if path.exists():
                yield aid, path.read_text(encoding="utf-8")
                continue
            if ctx is None:
                ctx = p.chromium.launch_persistent_context("browser_profile", headless=False)
                page = ctx.new_page()
            time.sleep(delay)
            html = None
            try:
                response = page.goto(LS + aid, wait_until="domcontentloaded", timeout=60000)
                status = response.status if response else 0
                start = time.time()
                while time.time() - start < 300:
                    if page.locator("table#checklist").count():
                        page.wait_for_load_state("load")
                        html = page.content()
                        break
                    title = page.title()
                    if "Attention Required" in title or status == 429:
                        raise Stop("LastSticker is blocking or rate limiting. Stop and try again much later.")
                    challenge = "Just a moment" in title
                    if not challenge and (status == 404 or time.time() - start > 20):
                        break  # a normal page with no checklist: probably a wrong ID
                    time.sleep(1)
            except Stop:
                raise
            except Exception as e:
                print(f"{aid}: {e}", file=sys.stderr)
            if html:
                path.write_text(html, encoding="utf-8")
            yield aid, html
        if ctx:
            ctx.close()


def saved_pages(folder, ids):
    by_id = {}
    for f in Path(folder).glob("*.htm*"):
        html = f.read_text(encoding="utf-8", errors="ignore")
        m = ID_IN_URL.search(html[:5000]) or re.search(r'<link[^>]+rel="canonical"[^>]+cards/([\w\-]+)', html)
        by_id[m[1] if m else f.stem] = html
    for aid in ids:
        yield aid, by_id.get(aid)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--albums", default="stickeristas_albums.csv")
    ap.add_argument("--map", action="store_true", help="only build or refresh the album ID map")
    ap.add_argument("--saved", help="folder of saved LastSticker pages")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--delay", type=float, default=6.0, help="seconds between LastSticker pages")
    ap.add_argument("--refresh", action="store_true", help="download pages again instead of using the caches")
    ap.add_argument("--only", nargs="+", help="albums: stickeristas URL or slug, LastSticker ID, or part of the name")
    ap.add_argument("--only-file", help="text file with one --only value per line")
    ap.add_argument("--retry", action="store_true", help="skip albums already marked OK")
    ap.add_argument("--info-only", action="store_true", help="only compare year and totals")
    args = ap.parse_args()
    wanted = list(args.only or [])
    if args.only_file:
        wanted += Path(args.only_file).read_text(encoding="utf-8").splitlines()
    wanted = [w.strip().lower() for w in wanted if w.strip()]
    chosen = bool(args.only or args.only_file)

    if chosen:
        if not MAP.exists():
            sys.exit("No laststicker_map.csv here. Run with --map first.")
        albums = [r for r in read_csv(MAP) if selected(r, wanted)]
        if not albums:
            sys.exit("No album in the map matches --only.")
    else:
        albums = flagged_albums(args.albums)
        known = {r["url"] for r in read_csv(MAP)} if MAP.exists() else set()
        if args.map or any(a["url"] not in known for a in albums):
            build_map(albums)  # keeps your edits and adds new albums
            if args.map or not known:
                return
    mapping = {r["url"]: (r.get("laststicker_id") or "").strip().rstrip("/").split("/")[-1] for r in read_csv(MAP)}
    todo = [a for a in albums if mapping.get(a["url"])]
    if args.retry and Path("albums_checked.csv").exists():
        ok = {(r["url"], r["laststicker_id"]) for r in read_csv("albums_checked.csv") if r["status"] == "OK"}
        todo = [a for a in todo if (a["url"], mapping[a["url"]]) not in ok]
    todo = todo[: args.limit]
    info = []
    ids = list(dict.fromkeys(mapping[a["url"]] for a in todo))
    if args.refresh and not args.saved:
        for aid in ids:
            (LS_CACHE / f"{aid}.html").unlink(missing_ok=True)
    pages = saved_pages(args.saved, ids) if args.saved else browser_pages(ids, args.delay)

    parsed, results, summary = {}, [], []
    before = {r["url"]: r for r in read_csv("albums_checked.csv")} if Path("albums_checked.csv").exists() else {}

    def save():
        audit.merge_csv("album_info.csv",
                        ["album", "url", "laststicker_id", "stickeristas_year", "stickeristas_total",
                         "stickeristas_rows", "laststicker_year", "laststicker_total", "laststicker_rows"],
                        info, [r[1] for r in info])
        if args.info_only:
            return
        # never replace a good result with a failure for the same LastSticker ID
        keep = {u for u, r in before.items() if r["status"] == "OK"}
        new = [r for r in summary if r[3] == "OK" or not (r[1] in keep and before[r[1]]["laststicker_id"] == r[2])]
        done = [r[1] for r in new]
        audit.merge_csv("stickeristas_checked.csv",
                        ["album", "url", "laststicker_url", "code", "stickeristas_label",
                         "laststicker_title", "footnote", "verdict", "suggested_fix"], results, done)
        audit.merge_csv("albums_checked.csv",
                        ["album", "url", "laststicker_id", "status", "footnotes_confirmed", "other_rows"], new, done)

    try:
        for aid, html in pages:
            parsed[aid] = parse_laststicker(html) if html else {}
            for a in (a for a in todo if mapping[a["url"]] == aid):
                ls = parsed[aid]
                if html:
                    page = audit.fetch(a["url"], 1.0, args.refresh) or ""
                    ss, lsi = audit.info_of(page), laststicker_info(html)
                    info.append([a["album"], a["url"], aid, *ss, len(audit.checklist(page)), *lsi, len(ls)])
                    if args.info_only:
                        print(f"{a['album']}: stickeristas {ss[0] or '?'} / {ss[1] or '?'}, "
                              f"LastSticker {lsi[0] or '?'} / {lsi[1] or '?'}", file=sys.stderr)
                        continue
                elif args.info_only:
                    print(f"{a['album']}: LastSticker page not found - check the ID", file=sys.stderr)
                    continue
                if not ls:
                    summary.append([a["album"], a["url"], aid, "NO LASTSTICKER CHECKLIST - check the ID", 0, 0])
                    continue
                rows = audit.checklist(audit.fetch(a["url"], 1.0, args.refresh) or "")
                same = sum(c in ls and key(l) in (key(ls[c][0]), key(ls[c][1])) for c, l, _ in rows)
                if not rows or same < len(rows) * 0.5:
                    summary.append([a["album"], a["url"], aid,
                                    f"DOUBTFUL MATCH - only {same}/{len(rows)} rows agree", 0, 0])
                    continue
                found = list(compare(rows, ls))
                for code, label, clean, foot, verdict, fix in found:
                    results.append([a["album"], a["url"], LS + aid, code, label, clean, foot, verdict, fix])
                confirmed = sum(f[4] == "FOOTNOTE CONFIRMED" for f in found)
                summary.append([a["album"], a["url"], aid, "OK", confirmed, len(found) - confirmed])
                CLEAN.mkdir(exist_ok=True)
                cards = "Total cards:" in (html or "")  # same columns as app.py
                write_csv(CLEAN / f"{aid}.csv", ["No.", "Title", "Section", "Type", "Category"],
                          [[no, v[1], v[2], v[3], "card" if cards or "card" in v[3].lower() else "sticker"]
                           for no, v in ls.items()])
                print(f"{a['album']}: {confirmed} footnotes confirmed, {len(found) - confirmed} other", file=sys.stderr)
            save()
    except (Stop, KeyboardInterrupt) as e:
        print(e or "Interrupted.", file=sys.stderr)
    save()
    unmapped = len(albums) - sum(bool(mapping.get(a["url"])) for a in albums)
    print(f"Done: {len(info) if args.info_only else len(summary)} albums processed, "
          f"{unmapped} without a LastSticker ID.", file=sys.stderr)


if __name__ == "__main__":
    main()
