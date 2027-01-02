"""Streamlit screens: Albums, Album detail, Capture and Data."""
import io
import os
import queue
import re
import zipfile

import pandas as pd
import streamlit as st
from sqlalchemy import select

import services
from db import LS, SS, Album, CsvFile, Finding, Mapping, Page, data_version, make_sessions, secrets_url

try:
    from scraper_utils import fetch_with_playwright
except ImportError:
    fetch_with_playwright = None

try:
    import capture_window
except ImportError:  # Playwright is not installed
    capture_window = None


def secret(name):
    try:
        return st.secrets.get(name)
    except Exception:  # no secrets file
        return None


def setting(name):
    value = os.environ.get(name) or secret(name)
    if not value and name == "DATABASE_URL":
        value = secrets_url()
    return value


TABLE_HEIGHT = 750  # pixels, about 20 albums; shorter lists get a shorter table

# No sign-in yet: set READ_ONLY = "1" on a shared deployment so visitors cannot change data.
READ_ONLY = str(setting("READ_ONLY") or "").lower() in ("1", "true", "yes")


@st.cache_resource(show_spinner="Loading...")
def sessions_for(url):
    return make_sessions(url)


def sessions():
    return sessions_for(setting("DATABASE_URL"))


def flash():
    for kind, text in st.session_state.pop("flash", []):
        getattr(st, kind)(text)


def tell(kind, text):
    st.session_state.setdefault("flash", []).append((kind, text))


def run_each(ids, kind, action):
    """Run `action(session, album)` per album, each in its own transaction, and report failures."""
    bar, failed = st.progress(0.0), []
    for n, album_id in enumerate(ids, 1):
        name = str(album_id)
        try:
            with sessions()() as s, s.begin():
                album = s.get(Album, album_id)
                name = album.title or album.external_id
                action(s, album)
            services.log(sessions(), kind, album_id, "ok")
        except Exception as e:
            failed.append(f"{name}: {e}")
            services.log(sessions(), kind, album_id, "failed", e)
        bar.progress(n / len(ids), text=name)
    tell("success", f"{kind}: {len(ids) - len(failed)} of {len(ids)} done.")
    if failed:
        tell("error", "\n\n".join(failed[:20]))


# Lists are read once and reused until this app writes something. MAX_AGE covers changes made elsewhere.
MAX_AGE = 600  # seconds


@st.cache_data(ttl=MAX_AGE, show_spinner="Loading...")
def cached_overview(url, version):
    with sessions()() as s:
        return services.overview(s)


@st.cache_data(ttl=MAX_AGE, show_spinner="Loading...")
def cached_ls_albums(url, version):
    with sessions()() as s:
        return services.ls_albums(s)


def load():
    sessions()  # connect, and start watching for writes
    if not READ_ONLY and st.session_state.get("activity_checked") != data_version():
        box = st.empty()
        services.fill_activity(sessions(), lambda done, total: box.progress(
            done / total, text=f"Reading users from saved pages: {done} of {total}. This happens once."))
        box.empty()
        st.session_state.activity_checked = data_version()
    return cached_overview(setting("DATABASE_URL"), data_version())


def match(a, b, pattern):
    x, y = re.search(pattern, a or ""), re.search(pattern, b or "")
    return "" if not (x and y) else ("✅" if x[0] == y[0] else "❌")


def queue_albums(ls_ids, left_out=()):
    st.session_state.queue = list(dict.fromkeys(ls_ids))
    st.session_state.queue_left_out = list(left_out)
    st.session_state.captured, st.session_state.skipped = set(), set()


def albums_page():
    st.title("📚 Albums")
    flash()
    rows = load()
    if not rows:
        st.info("The database is empty. Use the Data page to import your files or sync the album list.")
        return
    view = pd.DataFrame([{
        "id": r["id"], "Album ID": r["album_id"], "Title": r["title"], "LastSticker ID": r["ls_id"],
        "Year (SS)": r["year"], "Year (LS)": r["ls_year"], "Year": match(r["year"], r["ls_year"], r"\d{4}"),
        "Total (SS)": r["total"], "Total (LS)": r["ls_total"], "Total": match(r["total"], r["ls_total"], r"\d+"),
        "Rows (SS)": r["rows"], "Rows (LS)": r["ls_rows"],
        "Mapping": r["mapping"], "Status": r["status"], "To fix": r["to_fix"],
        "Users": r["usage"], "Collectors": r["collectors"], "Completed": r["completed"],
        "Needed": r["needed"], "Offered": r["offered"],
        "Saved (SS)": r["saved"], "Saved (LS)": r["ls_saved"],
        "SS page": r["url"], "LS page": r["ls_url"],
    } for r in rows])
    view = view.astype({name: "Int64" for name in ("Collectors", "Completed", "Needed", "Offered")})
    # Priority order: albums with errors that nobody uses yet come first
    rank = view["Users"].map({"nobody": 0, "collectors only": 1, "in use": 2, "unknown": 3})
    view = view.assign(_none=view["To fix"] == 0, _rank=rank).sort_values(
        ["_none", "_rank", "To fix", "Title"], ascending=[True, True, False, True]).drop(columns=["_none", "_rank"])

    left, right = st.columns([2, 1])
    search = left.text_input("Search title or ID").strip().lower()
    show = right.selectbox("Show", ["All", "Errors to fix", "Priority: errors, nobody needs or offers",
                                    "Nobody needs or offers", "Users unknown (page not saved)", "Year or total differs", "Doubtful match", "Questionable match", "Not found on LastSticker",
                                    "Guessed mapping", "Not mapped", "No LastSticker page"])
    mask = pd.Series(True, index=view.index)
    if search:
        mask &= (view["Title"].str.lower().str.contains(search, regex=False)
                 | view["Album ID"].str.lower().str.contains(search, regex=False)
                 | view["LastSticker ID"].str.lower().str.contains(search, regex=False))
    mask &= {
        "All": True,
        "Errors to fix": view["To fix"] > 0,
        "Priority: errors, nobody needs or offers": (
            (view["To fix"] > 0) & view["Users"].isin(["nobody", "collectors only"])),
        "Nobody needs or offers": view["Users"].isin(["nobody", "collectors only"]),
        "Users unknown (page not saved)": view["Users"] == "unknown",
        "Year or total differs": (view["Year"] == "❌") | (view["Total"] == "❌"),
        "Doubtful match": view["Status"].str.startswith("doubtful"),
        "Questionable match": view["Status"].str.startswith("questionable"),
        "Not found on LastSticker": view["Status"] == services.NOT_FOUND,
        "Guessed mapping": view["Mapping"] == "guess",
        "Not mapped": view["LastSticker ID"] == "",
        "No LastSticker page": (view["LastSticker ID"] != "") & (view["Rows (LS)"] == 0),
    }[show]
    shown = view[mask].reset_index(drop=True)
    st.caption(f"{len(shown)} of {len(view)} albums")
    links = {name: st.column_config.LinkColumn(name, display_text="open") for name in ("SS page", "LS page")}

    if READ_ONLY:
        st.dataframe(shown, hide_index=True, height=min(TABLE_HEIGHT, 35 * (len(shown) + 1) + 3),
                     column_config={"id": None, "Title": st.column_config.TextColumn(pinned=True), **links})
        return
    select_all = st.checkbox("Select all shown", help="Ticks every album in the filtered table.")
    shown.insert(0, "Run", select_all)
    buttons = st.container()  # above the table, filled once the ticked rows are known
    edited = st.data_editor(shown, hide_index=True, height=min(TABLE_HEIGHT, 35 * (len(shown) + 1) + 3),
                            key=f"albums_{search}_{show}_{select_all}",
                            disabled=[c for c in shown.columns if c not in ("Run", "LastSticker ID")],
                            column_config={"id": None, "Run": st.column_config.CheckboxColumn(pinned=True),
                                           "Title": st.column_config.TextColumn(pinned=True), **links})
    chosen = [int(i) for i in edited[edited["Run"]]["id"]]

    one, two, three, four, five = buttons.columns(5)
    mapped = {r["id"] for r in rows if r["ls_id"]}
    unmapped = len([i for i in chosen or [r["id"] for r in rows] if i not in mapped])
    if five.button(f"Suggest IDs ({unmapped})", disabled=not unmapped, help=(
            "Albums without a LastSticker ID: the ticked ones, or all of them if nothing is ticked. Existing IDs "
            "are never changed. Guesses are saved as 'guess' and confirmed when the captured page agrees. "
            "Downloads nothing. Save any IDs you typed first.")):
        box = st.empty()
        with sessions()() as s, s.begin():
            done, kept, unknown = services.suggest_mappings(s, chosen, lambda n, total: box.progress(
                n / total, text=f"Guessing IDs: {n} of {total}"))
        tell("success", f"{done} IDs suggested, {unknown} could not be guessed, {kept} already mapped and unchanged.")
        st.rerun()
    if four.button(f"Capture LastSticker ({len(chosen)})", disabled=not chosen, help=(
            "Ticked albums only. Opens the Capture page with them queued, so you can fetch or upload them one "
            "after another. Downloads nothing by itself. Save any IDs you typed first.")):
        picked = [r for r in rows if r["id"] in set(chosen)]
        queue_albums([r["ls_id"] for r in picked if r["ls_id"]], [r["title"] for r in picked if not r["ls_id"]])
        st.switch_page(CAPTURE)
    if one.button("Save LastSticker IDs", help=(
            "Saves every ID you edited in the table, ticked or not, and marks it confirmed. An emptied cell "
            "removes the mapping. Then compares using saved pages. Downloads nothing.")):
        before = dict(zip(shown["id"], shown["LastSticker ID"]))
        changed = [(int(i), str(v or "")) for i, v in zip(edited["id"], edited["LastSticker ID"])
                   if str(v or "") != before[i]]
        with sessions()() as s, s.begin():
            for album_id, value in changed:
                ss = s.get(Album, album_id)
                services.set_mapping(s, ss, value)
                services.compare_album(s, ss)
        tell("success", f"Saved {len(changed)} mappings.")
        st.rerun()
    if two.button(f"Refresh stickeristas ({len(chosen)})", disabled=not chosen, help=(
            "Ticked albums only. Downloads each stickeristas page again, saves it, updates title, year, total "
            "and rows, then checks and compares. Does not touch LastSticker.")):
        run_each(chosen, "refresh", services.refresh_stickeristas)
        st.rerun()
    if three.button(f"Compare again ({len(chosen)})", disabled=not chosen,
                    help=("Ticked albums only. Re-runs the name checks and the LastSticker comparison on saved "
                          "data. Downloads nothing.")):
        def again(s, ss):
            if not services.stickers(s, ss.id):
                raise services.Rejected("No saved stickeristas page. Refresh it first.")
            services.reread_info(s, ss)
            mapping = s.get(Mapping, ss.id)
            if mapping:
                services.reread_info(s, s.get(Album, mapping.ls_album_id))
            services.save_activity(s, ss.id, services.html_of(services.latest_page(s, ss.id)))
            services.audit_album(s, ss)
            services.compare_album(s, ss)
        run_each(chosen, "compare", again)
        st.rerun()


def show_users(r):
    if r["usage"] == "unknown":
        st.info("Users: unknown. Refresh the stickeristas page to check.")
        return
    counts = ", ".join(f"{name} {r[key]}" for name, key in (
        ("collectors", "collectors"), ("completed", "completed"), ("needed", "needed"), ("offered", "offered"))
        if r[key] is not None)
    when = f" (page saved {r['saved']:%Y-%m-%d})" if r["saved"] else ""
    if r["usage"] == "in use":
        st.warning(f"Users already need or offer items: {counts}{when}.")
    else:
        st.success(f"Nobody needs or offers items yet: {counts}{when}.")


def laststicker_download(r):
    if not r["ls_id"]:
        return
    with sessions()() as s:
        ls_album_id = s.get(Mapping, r["id"]).ls_album_id
        page = services.latest_pages(s, [ls_album_id]).get(ls_album_id)
    if not page:
        st.caption("No saved LastSticker page yet, so there is no CSV to download. Fetch or upload it on Capture.")
        return
    rows, extended = page_rows(setting("DATABASE_URL"), page[1], r["ls_id"], page[0])
    data = services.csv_bytes(rows)
    st.download_button(f"Download LastSticker CSV ({r['ls_id']}.csv)", data, f"{r['ls_id']}.csv", "text/csv", help=(
        "This album only. Built from the saved LastSticker page, with the same columns as the CSV app and the "
        "bookmarklet. Footnote text is left out."))
    if r["mapping"] != "confirmed" or r["status"].startswith("doubtful"):
        st.caption("⚠️ This mapping is not confirmed. Check that it is the right album before you use the file.")
    if extended:
        st.caption("⚠️ LastSticker has an extended checklist for this album. The file holds only the saved page.")


def detail_page():
    st.title("🔎 Album detail")
    flash()
    rows = {r["id"]: r for r in load()}
    if not rows:
        st.info("No albums yet.")
        return
    album_id = st.selectbox("Album", list(rows), format_func=lambda i: rows[i]["title"])
    r = rows[album_id]
    st.markdown(f"[Stickeristas page]({r['url']})" + (f" · [LastSticker page]({r['ls_url']})" if r["ls_url"] else ""))
    if r["status"]:
        st.write("Match:", r["status"])
    show_users(r)
    laststicker_download(r)

    with sessions()() as s:
        found = s.scalars(select(Finding).where(Finding.ss_album_id == album_id).order_by(Finding.id)).all()
        ours = services.stickers(s, album_id)
        mapping = s.get(Mapping, album_id)
        theirs = {x.code: x for x in services.stickers(s, mapping.ls_album_id)} if mapping else {}

    st.subheader("Findings")
    low = st.checkbox("Include low severity and 'same on LastSticker'")
    table = pd.DataFrame([{
        "id": f.id, "State": f.state, "Code": f.code, "Stickeristas name": f.label, "Problem": f.issue,
        "Severity": f.severity, "Suggested fix": f.suggested_fix, "Check": f.check,
    } for f in found if low or f.severity in ("high", "medium") or (f.check == "laststicker" and f.suggested_fix)])
    if table.empty:
        st.success("No findings.")
    elif READ_ONLY:
        st.dataframe(table, hide_index=True, column_config={"id": None})
    else:
        edited = st.data_editor(table, hide_index=True, key=f"findings_{album_id}_{low}",
                                disabled=[c for c in table.columns if c != "State"],
                                column_config={"id": None, "State": st.column_config.SelectboxColumn(
                                    "State", options=["open", "fixed", "ignored"], required=True)})
        if st.button("Save states", help=(
                "Saves the open, fixed or ignored state of the findings listed for this album. "
                "Changes nothing on either website.")):
            with sessions()() as s, s.begin():
                for finding_id, state in zip(edited["id"], edited["State"]):
                    s.get(Finding, int(finding_id)).state = state
            tell("success", "Saved.")
            st.rerun()
    if not table.empty:
        st.download_button("Download findings CSV", table.drop(columns="id").to_csv(index=False).encode("utf-8-sig"),
                           "findings.csv", "text/csv",
                           help="The findings listed above for this album, as last saved.")

    st.subheader("Checklists side by side")
    both = pd.DataFrame([{
        "Code": x.code, "Stickeristas": x.title,
        "LastSticker (clean)": theirs[x.code].clean_title if x.code in theirs else "",
        "LastSticker (with footnote)": theirs[x.code].title if x.code in theirs else "",
        "Section": x.section,
    } for x in ours])
    if both.empty:
        st.info("No stickeristas page saved yet. Refresh it from the Albums page.")
    else:
        st.dataframe(both, hide_index=True)
        st.download_button("Download checklist CSV", both.to_csv(index=False).encode("utf-8-sig"),
                           "checklist.csv", "text/csv", help="Every row of this album, both sites side by side.")


def ls_id_of(html, filename, known):
    """The LastSticker ID recorded in a saved page, else the file name."""
    for pattern in (r"saved from url=\(\d+\)https?://(?:www\.)?laststicker\.com/cards/([\w\-]+)",
                    r'<link[^>]+rel="canonical"[^>]+/cards/([\w\-]+)',
                    r'<meta[^>]+og:url[^>]+/cards/([\w\-]+)'):
        m = re.search(pattern, html)
        if m and m[1] in known:
            return m[1]
    stem = filename.rsplit(".", 1)[0]
    return stem if stem in known else ""


def store_ls(html, ls_id, source):
    try:
        with sessions()() as s, s.begin():
            album = services.get_album(s, LS, ls_id)
            count = services.save_page(s, album, html, source)
        services.log(sessions(), source, album.id, "ok")
        st.session_state.setdefault("captured", set()).add(ls_id)
        tell("success", f"{ls_id}: saved {count} rows.")
    except Exception as e:
        tell("error", f"{ls_id}: {e}")


def fetch_ls(row):
    with st.spinner(f"Waiting for the checklist of {row['title']}..."):
        html = fetch_with_playwright(row["ls_url"], headless=False, interactive=True,
                                     target_selector="table#checklist")
    if html.startswith("ERROR"):
        tell("error", f"{row['ls_id']}: {html}")
    else:
        store_ls(html, row["ls_id"], "browser")


def run_window(items):
    """One Chromium window for all waiting albums; returns when it closes."""
    factory, events = sessions(), queue.Queue()  # the window's thread must not call Streamlit

    def save(ls_id, html):
        with factory() as s, s.begin():
            album = services.get_album(s, LS, ls_id)
            count = services.save_page(s, album, html, "browser")
        services.log(factory, "browser", album.id, "ok")
        return count

    thread = capture_window.start(items, save, lambda *event: events.put(event))
    box, saved, failed = st.empty(), 0, {}
    box.info("Work in the Chromium window: Save and next, Skip or Stop. This page updates when it closes.")
    while thread.is_alive() or not events.empty():
        try:
            kind, ls_id, detail = events.get(timeout=0.5)
        except queue.Empty:
            continue
        if kind == "saved":
            saved += 1
            failed.pop(ls_id, None)
            st.session_state.captured.add(ls_id)
        elif kind == "missing":
            with factory() as s, s.begin():
                services.mark_not_found(s, ls_id)
            st.session_state.skipped.add(ls_id)
        elif kind == "skipped":
            failed.pop(ls_id, None)
            st.session_state.skipped.add(ls_id)
        else:
            failed[ls_id] = detail
        box.info(f"{saved} saved so far. Work in the Chromium window.")
    tell("success", f"Window closed: {saved} of {len(items)} saved.")
    if failed:
        tell("error", "\n\n".join(f"{i or 'Chromium'}: {e}" for i, e in failed.items()))


def capture_queue(albums):
    """Work through the ticked albums. Every LastSticker page is started by a click."""
    queued = st.session_state.get("queue", [])
    left_out = st.session_state.get("queue_left_out", [])
    if not queued and not left_out:
        st.caption("To capture several albums in a row, tick them on the Albums or CSV check page and click "
                   "Capture LastSticker.")
        return
    items = {i: albums[i] for i in queued if i in albums}
    captured = st.session_state.setdefault("captured", set())
    skipped = st.session_state.setdefault("skipped", set())

    st.subheader("Capture queue")
    if left_out:
        st.warning("Left out, no LastSticker ID: " + ", ".join(left_out))
    again = st.checkbox("Capture again albums that already have a saved page", help=(
        "Off: albums in the queue that already have a LastSticker page count as done."))
    done = {i for i, r in items.items() if i in captured or (r["ls_rows"] and not again)}
    waiting = [i for i in items if i not in done and i not in skipped]
    if items:
        st.progress(len(done) / len(items), text=f"{len(done)} of {len(items)} saved, {len(skipped - done)} skipped")

    if waiting:
        row = items[waiting[0]]
        st.markdown(f"**Next: {row['title']}** ({row['ls_id']}) · [open in your own browser]({row['ls_url']})")
        if st.button(f"Start capture window ({len(waiting)})", type="primary", disabled=capture_window is None,
                     help=("All waiting albums, in one Chromium window on this computer. Each page is saved and "
                           "compared when you click Save and next there; the next page opens only after your "
                           "click. Stop or close the window at any time.")):
            run_window([items[i] for i in waiting])
            st.rerun()
    elif items:
        st.success("Queue finished.")
    st.dataframe(pd.DataFrame([{
        "Status": "saved" if i in done else "skipped" if i in skipped else "waiting",
        "Title": r["title"], "LastSticker ID": i, "Page": r["ls_url"],
    } for i, r in items.items()]), hide_index=True,
        column_config={"Page": st.column_config.LinkColumn("Page", display_text="open")})
    again_col, clear_col, _ = st.columns([1, 1, 3])
    if skipped and again_col.button("Bring back skipped", help="Puts skipped albums back in the queue."):
        skipped.clear()
        st.rerun()
    if clear_col.button("Clear queue", help="Empties the queue. Saved pages are kept."):
        st.session_state.queue, st.session_state.queue_left_out = [], []
        st.rerun()


def capture_page():
    st.title("📥 Capture LastSticker pages")
    flash()
    if READ_ONLY:
        st.info("Not available on this read-only deployment.")
        return
    sessions()
    albums = cached_ls_albums(setting("DATABASE_URL"), data_version())
    if not albums:
        st.info("Nothing to capture yet. Add LastSticker IDs on the Albums page or upload files on CSV check.")
        return
    missing = [r for r in albums.values() if not r["ls_rows"]]
    st.metric("Albums without a saved LastSticker page", len(missing))
    include = st.checkbox("Also list albums that already have a page (to refresh them)")
    pool = {r["ls_id"]: r for r in (albums.values() if include else missing)}

    capture_queue(albums)

    st.subheader("Fetch a single album")
    st.caption("One album per click. A Chromium window opens on this computer; solve any check there.")
    if pool:
        choice = st.selectbox("Album", list(pool), format_func=lambda i: f"{pool[i]['title']} — {i}")
        st.markdown(f"[Open the page in your own browser]({pool[choice]['ls_url']})")
        if st.button("Fetch with browser", disabled=fetch_with_playwright is None, help=(
                "Only the album chosen above. Opens Chromium on this computer, saves the LastSticker page "
                "and compares it. A wrong ID can take five minutes to give up.")):
            fetch_ls(pool[choice])
            st.rerun()

    st.subheader("Upload saved pages")
    st.caption("Ctrl+S, then 'Webpage, HTML Only'. You can drop several files at once.")
    files = st.file_uploader("Saved LastSticker pages", type=["html", "htm"], accept_multiple_files=True)
    if files and st.button(f"Save {len(files)} pages", help=(
            "Every file dropped above. Each is matched to a listed album, saved and compared.")):
        known = set(albums)
        for f in files:
            html = f.getvalue().decode("utf-8", errors="ignore")
            ls_id = ls_id_of(html, f.name, known)
            if ls_id:
                store_ls(html, ls_id, "upload")
            else:
                tell("error", f"{f.name}: no listed album matches this file.")
        st.rerun()


@st.cache_data(show_spinner=False, persist="disk")
def page_rows(url, content_hash, ls_id, _page_id):
    with sessions()() as s:
        return services.laststicker_rows(services.html_of(s.get(Page, _page_id)), ls_id)


@st.cache_data(ttl=MAX_AGE, show_spinner="Loading...")
def cached_csv_results(url, version):
    """One dict per uploaded CSV, checked against the saved LastSticker page if there is one."""
    with sessions()() as s:
        files = s.execute(select(CsvFile, Album).join(Album, Album.id == CsvFile.album_id)
                          .order_by(Album.external_id)).all()
        pages = services.latest_pages(s, [album.id for _, album in files])
    out = []
    for file, album in files:
        mine = services.read_checklist_csv(file.content)
        r = dict(album_id=album.id, ls_id=album.external_id, url=album.url, csv_rows=len(mine),
                 page=None, check=None, extended=False, status="not captured")
        if album.id in pages:
            page_id, digest = pages[album.id]
            rows, r["extended"] = page_rows(url, digest, album.external_id, page_id)
            check = services.check_csv(mine, rows)
            r.update(page=rows, check=check, status=(
                "has errors" if check["footnote"] else
                "check by hand" if check["other"] or check["only_csv"] or check["only_page"] else "OK"))
        out.append(r)
    return out


def csv_page():
    st.title("🧾 CSV check")
    flash()
    if not READ_ONLY:
        files = st.file_uploader("Checklist CSV files, named <LastSticker ID>.csv", type=["csv"],
                                 accept_multiple_files=True)
        if files and st.button(f"Add {len(files)} files", help=(
                "Every file dropped above. Creates the LastSticker album if needed and keeps the file. "
                "A file uploaded again replaces the earlier one. Downloads nothing.")):
            added, failed = 0, []
            for f in files:
                try:
                    with sessions()() as s, s.begin():
                        services.save_csv(s, f.name, f.getvalue())
                    added += 1
                except Exception as e:
                    failed.append(f"{f.name}: {e}")
            tell("success", f"{added} files added.")
            if failed:
                tell("error", "\n\n".join(failed[:20]))
            st.rerun()

    sessions()
    results = cached_csv_results(setting("DATABASE_URL"), data_version())
    if not results:
        st.info("No CSV files yet.")
        return
    view = pd.DataFrame([{
        "LastSticker ID": r["ls_id"], "Status": r["status"],
        "Rows to correct": len(r["check"]["footnote"]) if r["check"] else None,
        "Footnotes on page": r["check"]["page_footnotes"] if r["check"] else None,
        "Other differences": len(r["check"]["other"]) if r["check"] else None,
        "Only in CSV": r["check"]["only_csv"] if r["check"] else None,
        "Only on page": r["check"]["only_page"] if r["check"] else None,
        "CSV rows": r["csv_rows"], "Page rows": len(r["page"]) if r["page"] is not None else None,
        "LS page": r["url"],
    } for r in results])
    numbers = ["Rows to correct", "Footnotes on page", "Other differences", "Only in CSV", "Only on page", "Page rows"]
    view = view.astype({name: "Int64" for name in numbers})

    left, right = st.columns([2, 1])
    search = left.text_input("Search ID").strip().lower()
    show = right.selectbox("Show", ["All", "Has errors", "Page has footnotes", "Check by hand", "Not captured", "OK"])
    mask = view["LastSticker ID"].str.lower().str.contains(search, regex=False)
    if show == "Page has footnotes":
        mask &= view["Footnotes on page"].fillna(0) > 0
    elif show != "All":
        mask &= view["Status"] == {"Has errors": "has errors", "Check by hand": "check by hand",
                                   "Not captured": "not captured", "OK": "OK"}[show]
    shown = view[mask].reset_index(drop=True)
    st.caption(f"{len(shown)} of {len(view)} files · {sum(r['status'] == 'has errors' for r in results)} with errors, "
               f"{sum(r['status'] == 'not captured' for r in results)} not captured")

    select_all = st.checkbox("Select all shown", help="Ticks every file in the filtered table.")
    shown.insert(0, "Run", select_all)
    buttons = st.container()
    edited = st.data_editor(
        shown, hide_index=True, height=min(TABLE_HEIGHT, 35 * (len(shown) + 1) + 3),
        key=f"csv_{search}_{show}_{select_all}", disabled=[c for c in shown.columns if c != "Run"],
        column_config={"Run": st.column_config.CheckboxColumn(pinned=True),
                       "LastSticker ID": st.column_config.TextColumn(pinned=True),
                       "LS page": st.column_config.LinkColumn("LS page", display_text="open")})
    ticked = set(edited[edited["Run"]]["LastSticker ID"])
    chosen = [r for r in results if r["ls_id"] in ticked]
    ready = [r for r in chosen if r["page"]]

    one, two, three = buttons.columns(3)
    if one.button(f"Capture LastSticker ({len(chosen)})", disabled=not chosen or READ_ONLY, help=(
            "Ticked files only. Opens the Capture page with their albums queued. Downloads nothing by itself.")):
        queue_albums([r["ls_id"] for r in chosen])
        st.switch_page(CAPTURE)
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
        for r in ready:
            z.writestr(f"{r['ls_id']}.csv", services.csv_bytes(r["page"]))
    two.download_button(f"Download corrected CSVs ({len(ready)})", packed.getvalue(), "corrected_csv.zip",
                        "application/zip", disabled=not ready, help=(
                            "Ticked files with a saved page, in one ZIP. Each CSV is rebuilt from the saved "
                            "LastSticker page without footnote text. Your uploaded files are not changed."))
    if three.button(f"Remove from list ({len(chosen)})", disabled=not chosen or READ_ONLY, help=(
            "Ticked files only. Deletes the uploaded CSV from the database. Saved pages and mappings are kept.")):
        with sessions()() as s, s.begin():
            for r in chosen:
                s.delete(s.get(CsvFile, r["album_id"]))
        tell("success", f"Removed {len(chosen)} files.")
        st.rerun()
    if len(ready) < len(chosen):
        buttons.caption(f"{len(chosen) - len(ready)} ticked files have no saved page yet and are not in the ZIP.")
    risky = [r["ls_id"] for r in ready if r["check"]["only_csv"] or r["extended"]]
    if risky:
        buttons.warning("The saved page may hold fewer rows than your file (extended checklist, or rows only in "
                        "the CSV). Check before you replace the file: " + ", ".join(risky))

    differing = {r["ls_id"]: r for r in results if r["check"] and (r["check"]["footnote"] or r["check"]["other"])}
    if differing:
        st.subheader("Differences")
        pick = differing[st.selectbox("File", list(differing))]
        st.dataframe(pd.DataFrame(
            [{"No.": no, "In your CSV": mine, "On LastSticker": page, "Reason": reason}
             for kind, reason in (("footnote", "footnote"), ("other", "other"))
             for no, mine, page in pick["check"][kind]]), hide_index=True)


def data_page():
    st.title("🗄️ Data")
    flash()
    url = setting("DATABASE_URL")
    st.write("Database:", "hosted (DATABASE_URL)" if url else "local file synccollection.db")
    if st.button("Reload lists", help=(
            "Lists are kept in memory to load faster. Use this after changing the database outside this app, "
            "for example with migrate.py. Changes no data.")):
        st.cache_data.clear()
        tell("success", "Lists will be read again.")
        st.rerun()
    if READ_ONLY:
        st.info("This deployment is read-only.")
        return
    if st.button("Sync the stickeristas album list", help=(
            "Reads the whole album list on stickeristas. Adds new albums and fills empty titles. Does not "
            "download album pages or delete anything. Takes a few minutes.")):
        try:
            with st.spinner("Reading the album list..."), sessions()() as s, s.begin():
                count = services.sync_album_list(s)
            tell("success", f"{count} albums listed.")
        except Exception as e:
            tell("error", str(e))
        st.rerun()

    st.subheader("Import earlier results")
    folder = st.text_input("Folder with the CSV files, cache and cache_laststicker").strip().strip('"')
    if st.button("Import", disabled=not folder, help=(
            "Reads the CSV files and cached pages in the folder. Albums that already have a saved page keep it. "
            "IDs in the map file can replace guessed ones. Downloads nothing.")):
        if not os.path.isdir(folder):
            st.error("That folder does not exist on the computer running the app.")
            return
        line = st.empty()
        result = services.import_folder(sessions(), folder, progress=line.text)
        tell("success", f"{result['albums']} albums; pages imported: {result['pages']}.")
        if result["failed"]:
            tell("warning", "Skipped:\n\n" + "\n\n".join(result["failed"][:20]))
        st.rerun()


CAPTURE = st.Page(capture_page, title="Capture", icon="📥", url_path="capture")

PAGES = [
    st.Page(albums_page, title="Albums", icon="📚", url_path="albums"),
    st.Page(detail_page, title="Album detail", icon="🔎", url_path="album-detail"),
    CAPTURE,
    st.Page(csv_page, title="CSV check", icon="🧾", url_path="csv-check"),
    st.Page(data_page, title="Data", icon="🗄️", url_path="data"),
]
