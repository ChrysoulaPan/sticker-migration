# SyncCollection

A sticker collection sync tool. You save LastSticker pages from your own browser and drop them into the app.

## 🚀 Navigation

| Page | Method | URL to export/fetch from LastSticker |
|---|---|---|
| **User from file** | Drag & Drop | `laststicker.com/user/[USERNAME]/collections` |
| **Album** | Automated browser, or save and Drag & Drop | `laststicker.com/cards/[ALBUM_ID]` |
| **Album Checklist from file** | Drag & Drop | `laststicker.com/cards/s/[CATEGORY_ID]` |

---

## 🛠 How to Export HTML

1. Visit the corresponding LastSticker URL in your browser.
2. Right-click anywhere on the page → **Inspect** (or press `F12`).
3. In the **Elements** tab, find the `<html>` tag.
4. Right-click it → **Copy** → **Copy outerHTML**.
5. Paste into a text editor (e.g. Notepad) and save as a `.html` file.
6. Drag and drop the saved file into the app's upload area.

> [!TIP]
> Alternatively, press `Ctrl + S` in your browser and save as **"Webpage, HTML Only"** for a quick export.

---

## 📚 Album

- **Fetch with browser:** a visible Chromium window opens. Solve any Cloudflare check there and keep the window open.
- **Saved files:** save the standard page with `Ctrl + S` and drop one or more files into the app.

With several albums, use the list or Previous/Next to move between results, or **Download all** to get every CSV in one ZIP. Cards and stickers are detected automatically.

Extended (`/checklist`) pages are temporarily unavailable. When LastSticker fixes them, set `EXTENDED_AVAILABLE = True` in `app.py`.

---

## ⚙️ Prerequisites

```bash
pip install -r requirements.txt
py -m playwright install chromium
```

## ▶️ Running the App

```bash
streamlit run app.py
```


## 🔖 Bookmarklet (no saving needed)

Open `bookmarklet/install.html` in your browser and drag the button to the bookmarks bar. On any LastSticker album page, click the bookmark to download the checklist as CSV. Files are named `_standard`, `_standard_CHECK_EXTENDED` (the album has an extended checklist; `/checklist` pages are temporarily unavailable) or `_extended`. The source is in `bookmarklet/checklist_to_csv.js`.
