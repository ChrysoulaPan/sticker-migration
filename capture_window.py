"""One Chromium window that works through a list of LastSticker albums.

The window never moves on by itself: the next page opens only when the person clicks in it.
"""
import asyncio
import os
import re
import threading
import time

from playwright.sync_api import Error, sync_playwright

# Draws the toolbar if it is missing (first load, reload after a check) and returns the last click.
TOOLBAR = """([label, note, ready]) => {
  let bar = document.getElementById('cap-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'cap-bar';
    bar.popover = 'manual';  // the top layer: above banners and ads, whatever their z-index
    bar.style.cssText = 'position:fixed;inset:0 0 auto 0;width:100%;max-width:100%;height:auto;margin:0;' +
      'border:0;box-sizing:border-box;z-index:2147483647;background:#1f2937;color:#fff;padding:10px 16px;' +
      'font:15px sans-serif;display:flex;gap:12px;align-items:center';
    const text = document.createElement('span');
    text.id = 'cap-text';
    text.style.flex = '1';
    bar.appendChild(text);
    for (const [id, name] of [['save', 'Save and next'], ['skip', 'Skip'], ['missing', 'No such page'], ['stop', 'Stop']]) {
      const b = document.createElement('button');
      b.id = 'cap-' + id;
      b.type = 'button';
      b.textContent = name;
      b.style.cssText = 'font:15px sans-serif;padding:8px 16px;cursor:pointer';
      b.onclick = () => { window.__capture = id; };
      bar.appendChild(b);
    }
    document.documentElement.appendChild(bar);
  }
  if (bar.showPopover && !bar.matches(':popover-open')) bar.showPopover();
  document.getElementById('cap-text').textContent = label + (note ? ' — ' + note : '');
  const save = document.getElementById('cap-save');
  save.disabled = !ready;
  save.style.opacity = ready ? 1 : 0.4;
  const action = window.__capture || '';
  window.__capture = '';
  return action;
}"""


def is_album_page(url, ls_id):
    return bool(re.search(rf"/cards/{re.escape(ls_id)}(/checklist)?/?($|[?#])", url))


def work(page, items, save, report, idle_seconds):
    status = [0]  # HTTP status of the last page the window itself loaded

    def loaded(response):
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            status[0] = response.status

    page.on("response", loaded)
    for number, item in enumerate(items, 1):
        label = f"{number} of {len(items)}: {item['title']} ({item['ls_id']})"
        problem, missing, status[0] = "", False, 0
        try:
            page.goto(item["ls_url"], wait_until="domcontentloaded", timeout=60000)
        except Error as e:
            if page.is_closed():
                return
            problem = str(e).splitlines()[0]
        deadline = time.time() + idle_seconds
        broken, told = 0, False
        while True:
            if page.is_closed() or time.time() > deadline:
                return
            try:
                right = is_album_page(page.url, item["ls_id"])
                ready = right and page.locator("table#checklist").count() > 0
                if right and not ready and not missing and (
                        status[0] == 404 or re.search(r"\b404\b|page not found", page.title(), re.I)):
                    missing = True
                    report("missing", item["ls_id"], "")
                if missing and not ready:
                    problem = "LastSticker has no such page: press Skip"
                note = problem or ("" if ready else
                                   "waiting for the checklist" if right else "this is a different page")
                action = page.evaluate(TOOLBAR, [label, note, ready])
                broken = 0
                if action == "stop":
                    return
                if action == "missing":
                    report("missing", item["ls_id"], "")
                    break
                if action == "skip":
                    report("skipped", item["ls_id"], "")
                    break
                if action == "save" and ready:
                    page.evaluate("document.getElementById('cap-bar').remove()")
                    try:
                        report("saved", item["ls_id"], save(item["ls_id"], page.content()))
                        break
                    except Exception as e:  # stay on the page so it can be retried or skipped
                        problem = f"not saved: {e}"[:200]
                        report("failed", item["ls_id"], str(e))
                page.wait_for_timeout(400)
            except Error as e:  # usually the page is reloading or navigating
                if page.is_closed():
                    return
                broken += 1
                if broken > 25 and not told:  # ten seconds: tell the app instead of failing silently
                    told = True
                    report("failed", item["ls_id"], "the toolbar cannot be shown: " + str(e).splitlines()[0])
                time.sleep(0.4)


def start(items, save, report, headless=False, idle_seconds=900):
    """Run the window in its own thread and return the thread. `save` and `report` are called from it."""
    def task():
        try:
            if os.name == "nt":
                asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless, args=["--start-maximized"])
                try:
                    # no_viewport: the page takes the size of the window, so nothing ends up off screen
                    work(browser.new_page(no_viewport=True), items, save, report, idle_seconds)
                finally:
                    browser.close()
        except Exception as e:
            report("error", "", str(e))

    thread = threading.Thread(target=task, daemon=True)
    thread.start()
    return thread
