import streamlit as st
from bs4 import BeautifulSoup
import pandas as pd
import re
from stickers_ui import PAGES as STICKERISTAS_PAGES
import unicodedata
import json
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED

try:
    from scraper_utils import fetch_with_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

# LastSticker currently cannot resolve /checklist pages. Set to True when it works again.
EXTENDED_AVAILABLE = False
UNAVAILABLE = "Temporarily unavailable"

st.set_page_config(page_title="SyncCollection", page_icon="📓", layout="wide")

# Parsing Utilities
def extract_all_collections(html):
    soup = BeautifulSoup(html, 'html.parser')
    results = []
    blocks = soup.find_all('div', class_='head_inner')
    for block in blocks:
        name = ""
        album_item = block.find('div', class_='album_item')
        if album_item:
            h3 = album_item.find(['h3', 'h4', 'b'])
            name = h3.text.strip() if h3 else ""
            if not name:
                links = album_item.find_all('a', href=re.compile(r'^/cards/'))
                for l in links:
                    if l.text.strip():
                        name = l.text.strip()
                        break
        if not name or name == "Collections": continue
        js_data = {}
        scripts = block.find_all('script')
        next_sib = block.find_next_sibling('script')
        if next_sib: scripts.append(next_sib)
        for script in scripts:
            script_text = script.get_text()
            if 'print_card_list' in script_text:
                try:
                    ids_match = re.search(r"cl\[0\]\s*=\s*\[(.*?)\]", script_text)
                    counts_match = re.search(r"cl\[2\]\s*=\s*\[(.*?)\]", script_text)
                    div_id_match = re.search(r"print_card_list\s*\(\s*cl\s*,\s*[^,]*\s*,\s*['\"]([^'\"]+)['\"]", script_text)
                    if ids_match and counts_match and div_id_match:
                        div_id = div_id_match.group(1)
                        raw_ids = re.findall(r"['\"]([^'\"]*)['\"]", ids_match.group(1))
                        raw_counts = counts_match.group(1).split(',')
                        ids = [x.strip() for x in raw_ids if x.strip()]
                        counts = [int(c.strip()) if c.strip().isdigit() else 1 for c in raw_counts]
                        stickers = []
                        for id_val, count_val in zip(ids, counts):
                            for _ in range(max(1, count_val)): stickers.append(id_val)
                        if stickers: js_data[div_id] = stickers
                except: pass
        exchange_lists = block.find_all('div', class_=lambda c: c and 'exchange_list' in c and 'cards_tooltip' in c)
        needed, offered = [], []
        for t in exchange_lists:
            t_id = t.get('id', '')
            stickers = js_data[t_id] if t_id in js_data else []
            if not stickers:
                for a in t.find_all('a'):
                    sid = a.get_text(strip=True)
                    if not sid: continue
                    m = 1
                    s = a.find_next_sibling('span')
                    if s and '(' in s.text:
                        mt = re.search(r'\((\d+)\)', s.text)
                        if mt: m = int(mt.group(1))
                    for _ in range(m): stickers.append(sid)
            if 'c_to_' in t_id: needed.extend(stickers)
            elif 'c_from_' in t_id: offered.extend(stickers)
        if name or needed or offered:
            results.append({"Collection Name": name, "Stickers Needed": ", ".join(needed), "Stickers Offered": ", ".join(offered)})
    return results

def extract_stickers_from_html(html):
    soup = BeautifulSoup(html, 'html.parser')
    table = soup.find('table', id='checklist')
    name = soup.find('h1').text.replace("Checklist", "").strip() if soup.find('h1') else ""
    year, total_text, t_type, t_count = "", "", "", 0
    bt = soup.find('p', class_='big_text')
    if bt:
        for span in bt.find_all('span'):
            txt = span.text.strip()
            if "Year:" in txt: year = txt.replace("Year:", "").strip()
            elif "Total stickers:" in txt: total_text = txt.replace("Total stickers:", "").strip(); t_type = "stickers"
            elif "Total cards:" in txt: total_text = txt.replace("Total cards:", "").strip(); t_type = "cards"
    if total_text:
        try: t_count = int("".join([c for c in total_text if c.isdigit()]))
        except: pass
    card_album = bool(bt) and "Total cards:" in bt.get_text()
    stickers = []
    if table:
        rows = table.find('tbody').find_all('tr') if table.find('tbody') else table.find_all('tr')
        for row in rows:
            cols = row.find_all(['td', 'th'])
            if len(cols) >= 4:
                for pz in row.select("div.pz"): pz.parent.decompose()  # puzzle piece footnote
                no, title, sec, typ = [c.get_text(strip=True) for c in cols[:4]]
                if no.lower() == "no." or title.lower() == "title": continue
                cat = "card" if (card_album or "card" in typ.lower()) else "sticker"
                stickers.append({"No.": no, "Title": title, "Section": sec, "Type": typ, "Category": cat})
    return name, year, total_text, t_type, t_count, stickers

def album_id_from_input(text):
    """Accepts an album ID or a full LastSticker album URL."""
    text = text.strip().split("?")[0].split("#")[0]
    m = re.search(r"/cards/([^/]+)", text)
    return m.group(1) if m else text.strip("/")

def is_block_page(html):
    """True if the saved file is a Cloudflare block/challenge page, not an album."""
    soup = BeautifulSoup(html, 'html.parser')
    title = soup.title.get_text() if soup.title else ""
    return "Attention Required" in title or "Just a moment" in title

def saved_page_url(html):
    """The address the page was saved from, if the file records it."""
    m = re.search(r"<!--\s*saved from url=\(\d+\)(\S+)", html)
    if m: return m.group(1)
    soup = BeautifulSoup(html, 'html.parser')
    tag = soup.find('link', rel='canonical', href=True)
    if tag: return tag['href']
    tag = soup.find('meta', property='og:url', content=True)
    return tag['content'] if tag else ""

def find_album_id(soup, url, name, typed_id):
    """The URL suffix of the album, read from the saved page."""
    m = re.search(r"/cards/([^/]+)(?:/checklist)?$", url)
    if m: return m.group(1)
    links = []  # (album ID, subpage) for every album link on the page
    for a in soup.find_all('a', href=True):
        m = re.match(r"(?:https?://(?:www\.)?laststicker\.com)?/cards/([^/?#]+)/?([^?#]*)", a['href'])
        if m and m.group(1) != "s": links.append((m.group(1), m.group(2)))
    ids = [i for i, _ in links]
    if typed_id in ids: return typed_id
    norm = lambda t: re.sub(r"[\W_]+", "", t.lower())
    for i in ids:
        if norm(i) == norm(name): return i
    # An album page links to its own subpages (checklist etc.) more than to other albums'
    own = [i for i, sub in links if sub]
    if own: return max(own, key=own.count)
    return typed_id

def describe_file(html, filename, typed_id="", page_url=""):
    """Returns (CSV name without extension, album ID to open if an extended version may exist)."""
    soup = BeautifulSoup(html, 'html.parser')
    url = (page_url or saved_page_url(html)).split("?")[0].split("#")[0].rstrip("/")
    title = soup.title.get_text().strip() if soup.title else ""
    is_extended = url.endswith("/checklist") or title.startswith("Checklist - ")
    h1 = soup.find('h1')
    name = h1.get_text().replace("Checklist", "").strip() if h1 else ""
    aid = find_album_id(soup, url, name, typed_id)
    if not aid:  # last resort: build it from the album name, then from the file name
        aid = re.sub(r"[^\w-]+", "_", name.lower().replace("'", "")).strip("_") or filename.rsplit(".", 1)[0]
    if is_extended: return aid, ""
    if any(re.search(rf"/cards/{re.escape(aid)}/checklist/?(?:[?#]|$)", a['href']) for a in soup.find_all('a', href=True)):
        return aid, aid
    return aid, ""

def extended_button(label, aid, key):
    if EXTENDED_AVAILABLE and aid:
        st.link_button(label, f"https://www.laststicker.com/cards/{aid}/checklist")
    else:
        st.button(label, disabled=True, help=None if EXTENDED_AVAILABLE else UNAVAILABLE, key=key)

def process_album_data(html, csv_name, ext_id, key):
    if is_block_page(html):
        st.error("This is a Cloudflare block page, not the album. Open the standard album page, wait until the checklist is visible, then try again.")
        return
    name, year, total, _, _, stickers = extract_stickers_from_html(html)
    st.subheader("Album Information")
    st.metric("Album", name); st.metric("Year", year); st.metric("Total", total)
    if not stickers:
        st.warning("No checklist found. Make sure the checklist table was visible on the album page.")
        return
    st.success(f"Found {len(stickers)} items.")
    if ext_id:
        st.warning("This album has an extended checklist, which is temporarily unavailable." if not EXTENDED_AVAILABLE else "This album has an extended checklist. Open it, save it and add it here too.")
        extended_button("Open extended page", ext_id, f"ext_{key}")
    st.json(stickers, expanded=False)
    st.download_button(f"Download {csv_name}.csv", to_csv_bytes(stickers), f"{csv_name}.csv", "text/csv", key=f"csv_{key}")

def show_results(results):
    """Shows one album at a time, with a list and Previous/Next to move between them."""
    if len(results) > 1:
        count = len(results)
        if st.session_state.get("album_index", 0) >= count: st.session_state.album_index = 0
        def step(by): st.session_state.album_index = (st.session_state.get("album_index", 0) + by) % count
        st.divider()
        previous, picker, following = st.columns([1, 4, 1], vertical_alignment="bottom")
        previous.button("◀ Previous", on_click=step, args=(-1,), use_container_width=True)
        following.button("Next ▶", on_click=step, args=(1,), use_container_width=True)
        index = picker.selectbox(f"Album results ({count}). ⚠️ means it has an extended checklist.", range(count), key="album_index",
            format_func=lambda i: f"{i + 1}. {results[i]['csv']}" + (" ⚠️" if results[i]['ext'] else ""))
        download_all_button(results)
    else:
        index = 0
    r = results[index]
    st.divider()
    st.caption(r["source"])
    process_album_data(r["html"], r["csv"], r["ext"], index)

def unique_name(name, used):
    """name, then name_2, name_3 and so on."""
    candidate, number = name, 2
    while candidate in used:
        candidate, number = f"{name}_{number}", number + 1
    used.add(candidate)
    return candidate

def to_csv_bytes(stickers):
    return pd.DataFrame(stickers).to_csv(index=False).encode('utf-8')

def download_all_button(results):
    """One ZIP holding the CSV of every album that has a checklist."""
    out, count = BytesIO(), 0
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        for r in results:
            stickers = [] if is_block_page(r["html"]) else extract_stickers_from_html(r["html"])[5]
            if stickers:
                archive.writestr(f"{r['csv']}.csv", to_csv_bytes(stickers))
                count += 1
    if count:
        st.download_button(f"Download all ({count} CSV files, ZIP)", out.getvalue(), "albums_csv.zip", "application/zip",
            type="primary", icon=":material/folder_zip:", use_container_width=True, key="csv_all")

def process_category_html(html):
    soup = BeautifulSoup(html, 'html.parser')
    items = soup.find_all('div', class_='album_item')
    albums = []
    for item in items:
        a = item.find('a', href=True)
        aid = a['href'].split('/')[-2].replace("-checklist", "").strip() if a else ""
        h3 = item.find('h3')
        if h3:
            ft = h3.text.strip(); d = ft; p = ""
            b = h3.find('b')
            if b: d = b.text.strip()
            m = re.search(r'\(([^)]+)\)$', ft)
            if m:
                p = m.group(1).strip()
                if not b: d = ft[:m.start()].strip()
            yr, tot, cat = "", "", ""
            for span in item.find_all('span'):
                tx = span.text.strip()
                if "Year:" in tx: yr = tx.replace("Year:", "").strip()
                elif "Total stickers:" in tx: tot = tx.replace("Total stickers:", "").strip(); cat = "Stickers"
                elif "Total cards:" in tx: tot = tx.replace("Total cards:", "").strip(); cat = "Cards"
            albums.append({"Album Description": d, "Publisher": p, "Year": yr, "Total Count": tot, "Category": cat, "Stickeristas": False})
    return albums

# Pages
def user_page():
    st.title("👤 User from file")
    st.info(
        "**Instructions**\n\n"
        "1. Open `laststicker.com/user/[USERNAME]/collections` in your browser. Sign in if the site asks.\n"
        "2. When the collections are visible, press **Ctrl+S** and choose **Webpage, HTML Only**.\n"
        "3. Drop the saved file below.\n"
        "4. Check the results, then click **Download CSV**. It lists each collection with its needed and offered stickers."
    )
    up = st.file_uploader("Upload Collections HTML", type=["html"])
    if up:
        res = extract_all_collections(up.read().decode("utf-8", errors="ignore"))
        st.success(f"Found {len(res)} collections.")
        st.json(res)
        st.download_button("Download CSV", pd.DataFrame(res).to_csv(index=False).encode('utf-8'), "collections.csv", "text/csv")

def album_page():
    st.title("📓 Album")
    st.info(
        "**Instructions**\n\n"
        "Get an album in either of two ways:\n\n"
        "- **Automated browser:** enter the album ID or URL and click **Fetch with browser**. A Chromium window opens. "
        "If a Cloudflare check appears, solve it there and keep the window open until the app has the checklist.\n"
        "- **Saved files:** open the standard page, press **Ctrl+S** when the checklist is visible, choose **Webpage, HTML Only** "
        "and drop the file below. You can drop several at once.\n\n"
        "Then pick an album in the results and download its CSV. Cards and stickers are detected automatically. "
        "Extended checklists are temporarily unavailable."
    )
    aid = album_id_from_input(st.text_input("Album ID or URL", placeholder="e.g. panini_podosfairo_1979-1980"))
    fetch_col, standard_col, extended_col = st.columns(3)
    fetch = fetch_col.button("Fetch with browser", type="primary", disabled=not (aid and PLAYWRIGHT_AVAILABLE))
    if aid:
        standard_col.link_button("Open standard page", f"https://www.laststicker.com/cards/{aid}")
    with extended_col:
        extended_button("Open extended page", aid, "ext_top")
    if not PLAYWRIGHT_AVAILABLE:
        st.caption("Automated browser not installed. See the README prerequisites.")

    fetched = st.session_state.setdefault("fetched", {})  # album ID -> page HTML, kept across reruns
    if fetch:
        url = f"https://www.laststicker.com/cards/{aid}"
        with st.spinner("Fetching..."):
            html = fetch_with_playwright(url, None, None, headless=False, interactive=True, target_selector="table#checklist")
        if html.startswith("ERROR"):
            st.error(html)
        else:
            fetched.pop(aid, None)
            fetched[aid] = html
            st.session_state.album_index = 0

    files = st.file_uploader("Saved album pages", type=["html", "htm"], accept_multiple_files=True) or []
    results, used = [], set()
    for fetched_id, html in reversed(list(fetched.items())):  # newest first
        name, ext_id = describe_file(html, fetched_id, fetched_id, f"https://www.laststicker.com/cards/{fetched_id}")
        results.append({"source": "Fetched with browser", "html": html, "csv": unique_name(name, used), "ext": ext_id})
    for up in files:
        html = up.getvalue().decode("utf-8", errors="ignore")
        name, ext_id = describe_file(html, up.name, aid if len(files) == 1 else "")
        results.append({"source": up.name, "html": html, "csv": unique_name(name, used), "ext": ext_id})
    if fetched:
        st.button("Clear fetched albums", on_click=fetched.clear)
    if results:
        show_results(results)

def checklist_page():
    st.title("🗂️ Album Checklist from file")
    st.info(
        "**Instructions**\n\n"
        "1. Open the category page `laststicker.com/cards/s/[CATEGORY_ID]` in your browser.\n"
        "2. When the albums are visible, press **Ctrl+S** and choose **Webpage, HTML Only**.\n"
        "3. Drop the saved file below.\n"
        "4. Tick **Stickeristas** for the albums you want marked, then click **Download Excel**."
    )
    up = st.file_uploader("Upload Category Page HTML", type=["html"])
    if up:
        albums = process_category_html(up.read().decode("utf-8", errors="ignore"))
        if albums:
            st.success(f"Found {len(albums)} albums.")
            df = pd.DataFrame(albums)
            edited_df = st.data_editor(df, column_config={"Stickeristas": st.column_config.CheckboxColumn("Stickeristas", default=False)}, disabled=["Album Description", "Publisher", "Year", "Total Count", "Category"], hide_index=True, use_container_width=True)
            df_exp = edited_df.copy()
            df_exp["Stickeristas"] = df_exp["Stickeristas"].apply(lambda x: "Yes" if x else "")
            out = BytesIO()
            with pd.ExcelWriter(out, engine='openpyxl') as wr: df_exp.to_excel(wr, index=False)
            st.download_button("Download Excel", out.getvalue(), "albums.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

# Navigation
navigation = st.navigation({
    "Albums": [
        st.Page(album_page, title="Album", icon="📓", default=True),
        st.Page(checklist_page, title="Album Checklist from file", icon="🗂️", url_path="album-checklist"),
    ],
    "Stickeristas": STICKERISTAS_PAGES,
    "Collectors": [
        st.Page(user_page, title="User from file", icon="👤", url_path="user"),
    ],
})
st.sidebar.markdown("### 🔄 SyncCollection")
st.sidebar.caption("**Album**: one or more albums to CSV\n\n**Album Checklist**: a category to Excel\n\n**User**: a collector's needed and offered stickers")
navigation.run()
