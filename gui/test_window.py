"""Window behaviour checks: gui/ui (index.html + app.js) in headless Chromium with a stand-in for the Tauri side
(status, detail and act answered from this script). No window opens and no loadq runs.

    python gui/test_window.py [APP_JS]     (APP_JS: another app.js to test instead, e.g. an older copy as a control)

Needs Playwright with its Chromium (`pip install playwright`, `playwright install chromium`). Prints PASS/FAIL
lines and N/M at the end; exit 0 only when every check passes.
"""
from __future__ import annotations

import functools
import http.server
import os
import sys
import threading

sys.stdout.reconfigure(errors="backslashreplace")  # a cp1252 console cannot print the window's arrow
UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
res = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{str(detail)[:300]}]" if detail else ""), flush=True)


# The stand-in: invoke() answers from window.__mock, records every act in window.__acts.
MOCK = r"""
window.__acts = [];
window.__mock = { status: null, detail: {} };
const T0 = Date.now() / 1000;
window.__row = (id, o) => Object.assign({ id, label: id + "-label", state: "wait", prio: 1, t_enq: T0 - 60, cpu: 1,
  mem: 100, ver: 99, ticket: id + "-tk", grp: "g", why: "waits for " + id }, o || {});
window.__setRows = (rows) => { window.__mock.status = { version: "t", ncpu: 14, config: { mem_floor_mb: 1000, cpu_tokens: 8 },
  pressure: { avail_mb: 8000, total_mb: 16000 }, leases: rows, others: [], recent: [] }; };
window.__setRows([]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
window.__TAURI__ = { event: { listen: () => {} }, core: { invoke: async (cmd, a) => {
  if (cmd === "status") return JSON.stringify(window.__mock.status);
  if (cmd === "where_loadq") return "stand-in";
  if (cmd === "tray_text" || cmd === "notify") return "";
  if (cmd === "act") { window.__acts.push(a.verb + " " + (a.id || a.target || "") + (a.scope ? " " + a.scope + (a.clear ? " clear" : " " + (a.prio || "")) : "") + (a.hours ? " h" + a.hours : "") + (a.gb != null ? " " + a.gb : "")); return "ok"; }
  if (cmd === "detail") {
    const d = window.__mock.detail[a.id] || {};
    if (d.delay) await sleep(d.delay);
    if (d.error) throw "detail failed for " + a.id;
    const r = window.__mock.status.leases.find((x) => x.id === a.id) || window.__row(a.id);
    return JSON.stringify({ entry: r, tree: [], history: [], log_tail: "log of " + a.id });
  }
  throw "unknown " + cmd;
} } };
"""


def main() -> int:
    from playwright.sync_api import sync_playwright

    app_js = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(UI, "app.js")
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    handler = functools.partial(Quiet, directory=UI)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/index.html"
    body = open(app_js, "rb").read()
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)

        def page(rows):
            pg = br.new_page()
            pg.add_init_script(MOCK)
            pg.route("**/app.js", lambda route: route.fulfill(body=body, content_type="text/javascript"))
            pg.goto(url)
            pg.evaluate(f"window.__setRows({rows}.map(([id, o]) => window.__row(id, o)))")
            pg.evaluate("refresh()")
            pg.wait_for_selector("#q tbody tr[data-id]")
            return pg

        def tick(pg, *ids):
            for i in ids:
                pg.click(f'#q tbody tr[data-id="{i}"] input[type=checkbox]')

        two = '[["aaa", {}], ["bbb", {}]]'

        # 1. a row hidden by the search filter is not in a batch action
        pg = page(two)
        tick(pg, "aaa", "bbb")
        pg.fill("#filter", "bbb")
        pg.click('#selbar [data-batch="cancel"]')
        pg.click("#c-yes")
        pg.wait_for_function("document.getElementById('msg').textContent.includes('done')", timeout=5000)
        acts = pg.evaluate("window.__acts")
        check("filter: Cancel selected acts only on the shown row", acts == ["cancel bbb-tk"], acts)
        pg.close()

        # 2. the right-click menu on a shown row with a hidden one selected
        pg = page(two)
        tick(pg, "aaa", "bbb")
        pg.fill("#filter", "bbb")
        pg.click('#q tbody tr[data-id="bbb"] td:nth-child(3)', button="right")
        pg.click('#menu [data-a="cancel"]')
        pg.click("#c-yes")
        pg.wait_for_function("document.getElementById('msg').textContent.includes('done')", timeout=5000)
        acts = pg.evaluate("window.__acts")
        check("filter: the right-click menu acts only on shown rows", acts == ["cancel bbb-tk"], acts)
        pg.close()

        # 3. Ctrl+A selects what is shown, not the whole queue
        pg = page(two)
        pg.fill("#filter", "bbb")
        pg.click("#q thead")  # focus out of the search box
        pg.keyboard.press("Control+a")
        check("Ctrl+A: selects only the shown rows", pg.text_content("#selcount") == "1 selected", pg.text_content("#selcount"))
        pg.close()

        # 4. a collapsed group hides its rows from a batch action too
        pg = page('[["aaa", {"prio": 0}], ["bbb", {"prio": 2}]]')
        tick(pg, "aaa", "bbb")
        pg.select_option("#group", "prio")
        pg.click("#q tbody tr.grp:has-text('interactive') td:nth-child(2)")  # collapse aaa's group
        pg.click('#selbar [data-batch="cancel"]')
        pg.click("#c-yes")
        pg.wait_for_function("document.getElementById('msg').textContent.includes('done')", timeout=5000)
        acts = pg.evaluate("window.__acts")
        check("collapsed group: its rows are not in a batch action", acts == ["cancel bbb-tk"], acts)
        pg.close()

        # 5. Escape on the confirm box answers No (it used to leave the action waiting for ever)
        pg = page(two)
        pg.evaluate("window.__r = 'hung'; confirmBox('test?').then((v) => { window.__r = v; }); 0")
        pg.wait_for_timeout(100)
        pg.keyboard.press("Escape")
        pg.wait_for_timeout(500)
        got = pg.evaluate("[window.__r, document.getElementById('confirm').open]")
        check("confirm box: Escape closes it and resolves it as No", got == [False, False], got)
        pg.close()

        # 6. a row that starts while the Cancel box is open is not stopped without being asked again
        pg = page('[["aaa", {}]]')
        pg.click('#q tbody tr[data-id="aaa"] td:nth-child(3)', button="right")
        pg.click('#menu [data-a="cancel"]')
        pg.evaluate("window.__setRows([window.__row('aaa', { state: 'run', t_start: Date.now() / 1000 })])")
        pg.click("#c-yes")
        pg.wait_for_timeout(500)
        second = pg.evaluate("document.getElementById('confirm').open && document.getElementById('confirm-text').textContent")
        check("cancel: a run that started meanwhile is asked about again", bool(second) and "started" in str(second), second)
        if second:
            pg.click("#c-no")
        pg.wait_for_timeout(300)
        acts = pg.evaluate("window.__acts")
        check("cancel: answering No to that leaves the started run alone", acts == [], acts)
        pg.close()

        # 7. detail pane: opening B while B's request is slow does not leave A's details or Cancel button active
        pg = page(two)
        pg.click('#q tbody tr[data-id="aaa"] td:nth-child(3)')
        pg.wait_for_function("document.getElementById('d-log').textContent === 'log of aaa'", timeout=5000)
        pg.evaluate("window.__mock.detail.bbb = { delay: 1500 }")
        pg.click('#q tbody tr[data-id="bbb"] td:nth-child(3)')
        pg.wait_for_timeout(200)
        mid = pg.evaluate("[document.getElementById('d-log').textContent, document.getElementById('d-actions').children.length,"
                          " document.getElementById('d-title').textContent]")
        check("detail: while B loads, A's output and buttons are gone", mid[0] != "log of aaa" and mid[1] == 0
              and "aaa" not in mid[2], mid)
        pg.wait_for_function("document.getElementById('d-log').textContent === 'log of bbb'", timeout=5000)
        pg.close()

        # 8. detail pane: a late error for A does not show over B
        pg = page(two)
        pg.evaluate("window.__mock.detail.aaa = { delay: 800, error: true }")
        pg.click('#q tbody tr[data-id="aaa"] td:nth-child(3)')
        pg.wait_for_timeout(100)
        pg.click('#q tbody tr[data-id="bbb"] td:nth-child(3)')
        pg.wait_for_timeout(1200)
        st = pg.evaluate("[document.getElementById('msg').textContent, document.getElementById('d-title').textContent]")
        check("detail: a late error for the earlier row is dropped", "aaa" not in st[0] and "bbb" in st[1], st)
        pg.close()

        # 9. the banner: the runner's order when status gives it, an honest label when it does not
        pg = page('[["aaa", {"prio": 0}], ["bbb", {"prio": 2}]]')
        k1 = pg.text_content("#banner-k") if pg.query_selector("#banner-k") else pg.text_content("#banner b")
        check("banner: without the runner's order it does not claim 'Next in line'", "Next in line" not in k1, k1)
        pg.evaluate("window.__setRows([window.__row('aaa', { prio: 0, queue_pos: 1 }), window.__row('bbb', { prio: 2, queue_pos: 0 })]); refresh()")
        pg.wait_for_timeout(300)
        txt = pg.text_content("#banner")
        check("banner: with queue_pos it names the runner's next entry", "bbb-label" in txt and "Next in line" in txt, txt)
        pg.close()

        # 10. project / session priority (owner request 2026-12-14): both columns shown, the line ordered by the rank,
        # and the menu raises the whole project or session through one entry
        lvl = '{"kind": "project", "name": "Tools/alpha", "prio": 0}'
        pg = page('[["aaa", {"t_enq": 1}], ["bbb", {"t_enq": 2, "cwd": "C:/p/alpha", "level": ' + lvl + ', "eff_prio": 0}]]')
        cells = pg.evaluate("""[...document.querySelectorAll('#q tbody tr[data-id="bbb"] td')].map((t) => t.textContent)""")
        check("columns: the project priority is shown with its project", "interactive - project Tools/alpha" in cells, cells)
        check("columns: the task priority shows its own and what it ranks as", "normal \u2192 ranks interactive" in cells, cells)
        other = pg.evaluate("""[...document.querySelectorAll('#q tbody tr[data-id="aaa"] td')].map((t) => t.textContent)""")
        check("columns: control - a run without one shows '-' and its own priority", "-" in other and "normal" in other, other)
        order = pg.evaluate("[...document.querySelectorAll('#q tbody tr[data-id]')].map((t) => t.dataset.id)")
        check("order: the raised later run is listed first", order == ["bbb", "aaa"], order)
        pg.click('#q tbody tr[data-id="aaa"] td:nth-child(3)', button="right")
        dis = pg.evaluate("""['proj-up', 'lvl-clear'].map((k) => document.querySelector('#menu [data-a="' + k + '"]').disabled)""")
        check("menu: without a folder 'raise project' is off; without a level 'remove' is off", dis == [True, True], dis)
        pg.mouse.click(5, 5)
        pg.evaluate("window.__setRows([window.__row('ccc', { cwd: 'C:/p/beta', sid: '11111111-2222-3333-4444-555555555555' })]); refresh()")
        pg.wait_for_selector('#q tbody tr[data-id="ccc"]')
        pg.click('#q tbody tr[data-id="ccc"] td:nth-child(3)', button="right")
        pg.click('#menu [data-a="proj-up"]')
        pg.wait_for_timeout(300)
        pg.click('#q tbody tr[data-id="ccc"] td:nth-child(3)', button="right")
        pg.click('#menu [data-a="ses-up"]')
        pg.wait_for_timeout(300)
        acts = pg.evaluate("window.__acts")
        check("menu: raise project / session send one level action through the entry",
              acts == ["level ccc-tk project interactive", "level ccc-tk session interactive"], acts)
        # 2026-12-17: an entry an older loadq queued is not reordered by a level: the column says so; a run's time
        # shows the awake time the limit counts when sleep made it differ from the clock time
        pg.evaluate("""window.__setRows([
          window.__row('old', { ver: 2, level: { kind: 'project', name: 'Dilay', prio: 0, applied: false }, eff_prio: 1 }),
          window.__row('run', { state: 'run', pid: 1, t_start: Date.now() / 1000 - 21 * 3600, awake_s: 53 * 60 }),
          window.__row('run2', { state: 'run', pid: 2, t_start: Date.now() / 1000 - 600, awake_s: 590 })]); refresh()""")
        pg.wait_for_selector('#q tbody tr[data-id="old"]')
        cells = lambda i: pg.evaluate("[...document.querySelectorAll('#q tbody tr[data-id=\"" + i + "\"] td')].map((t) => t.textContent)")
        c_old = cells("old")
        check("columns: a level on an older copy's entry is marked not applied, its rank stays its own",
              any("not applied" in x for x in c_old) and "normal" in c_old, c_old)
        c_run = cells("run")
        check("time: a run that slept shows its awake time beside the clock time",
              any(x.startswith("running 21") and "53" in x and "awake" in x for x in c_run), c_run)
        c_run2 = cells("run2")
        check("time: control - a run that did not sleep shows the clock time only",
              any(x.startswith("running ") and "awake" not in x for x in c_run2), c_run2)
        # 2026-12-17: the Priorities tab lists projects and sessions and sets their priority directly
        pg.evaluate("""window.__acts.length = 0; window.__mock.status.priorities = {
          projects: [{ key: 'c:/p/dilay', folder: 'C:/p/Dilay', name: 'Dilay', waiting: 2, running: 1, level: null },
                     { key: 'c:/p/old', folder: null, name: 'Old', waiting: 0, running: 0, level: { prio: 0, until: null, name: 'Old' } }],
          sessions: [{ key: '11111111-2222-3333-4444-555555555555', name: 'Exam plan', waiting: 1, running: 0, level: { prio: 2, until: null } }] };
          refresh()""")
        has_tab = pg.evaluate("!!document.querySelector('.tabs [data-tab=\"prio\"]')")
        check("priorities: the window has a Priorities tab", has_tab)
        if has_tab:
            pg.click('.tabs [data-tab="prio"]')
            try:
                pg.wait_for_selector('#p-proj tbody tr[data-key]', timeout=5000)
            except Exception:
                has_tab = False
                check("priorities: the tab lists the projects", False, "no rows")
        if has_tab:
            prow = pg.evaluate("""[...document.querySelectorAll('#p-proj tbody tr')].map((tr) => [...tr.querySelectorAll('td')].map((t) => t.textContent))""")
            check("priorities: every project is listed with its counts and setting",
                  len(prow) == 2 and prow[0][0] == "Dilay" and prow[0][2:4] == ["2", "1"] and prow[0][-2] == "-" and prow[1][-2].startswith("higher"), prow)
            dis = pg.evaluate("""[...document.querySelectorAll('#p-proj tbody tr')].map((tr) => [...tr.querySelectorAll('button')].map((b) => b.disabled))""")
            check("priorities: 'Remove' is off without a setting; the level already set is off", dis == [[False, False, False, True], [True, False, False, False]], dis)
            pg.click('#p-proj tbody tr:nth-child(1) button[data-prio="interactive"]')
            pg.wait_for_timeout(300)
            pg.click('#p-proj tbody tr:nth-child(2) button[data-prio="clear"]')
            pg.wait_for_timeout(300)
            pg.click('#p-ses tbody tr[data-key] button[data-prio="normal"]')
            pg.wait_for_timeout(300)
            acts = pg.evaluate("window.__acts")
            check("priorities: the buttons set and remove by folder (or the stored key) and by session id",
                  acts == ["level-of C:/p/Dilay project interactive", "level-of c:/p/old project clear",
                           "level-of 11111111-2222-3333-4444-555555555555 session normal"], acts)
        # 2026-12-17: right-click a project or session; columns fit, resize and hide; text size; CPU token limit
        pg.close()
        rows4 = '[["w1", {"ticket": "w1-tk"}], ["w2", {"ticket": "w2-tk"}], ["r1", {"state": "run", "t_start": Date.now()/1000-60}], ["x9", {}]]'
        pg = page(rows4)

        def reopen():  # a reload runs the stand-in again with an empty queue: give it the rows back
            pg.reload()
            pg.evaluate(f"window.__setRows({rows4}.map(([id, o]) => window.__row(id, o)))")
            pg.evaluate("refresh()")
            pg.wait_for_selector("#q tbody tr[data-id]")
        pg.evaluate("""window.__acts.length = 0; window.__mock.status.priorities = {
          projects: [{ key: 'c:/p/dilay', folder: 'C:/p/Dilay', name: 'Dilay', waiting: 2, running: 1, level: null, ids: ['w1', 'w2', 'r1'] }],
          sessions: [{ key: '11111111-2222-3333-4444-555555555555', name: 'Exam plan', project: 'Dilay', waiting: 1, running: 0,
                       level: null, ids: ['w1'] }] }; refresh()""")
        pg.click('.tabs [data-tab="prio"]')
        pg.wait_for_selector('#p-proj tbody tr[data-key]', timeout=5000)
        pg.click('#p-proj tbody tr[data-key]', button="right")
        has_pm = pg.evaluate("!!document.getElementById('pmenu') && !document.getElementById('pmenu').hidden")
        check("priorities: right-clicking a project opens its menu", has_pm)
        if has_pm:
            label = pg.text_content('#pmenu [data-p="start-all"]')
            check("priorities menu: 'start all' names how many wait", "2 waiting" in label, label)
            pg.click('#pmenu [data-p="start-all"]')
            pg.click("#c-yes")
            pg.wait_for_function("document.getElementById('msg').textContent.includes('done')", timeout=5000)
            acts = pg.evaluate("window.__acts")
            check("priorities menu: 'start all' starts exactly the project's waiting runs", sorted(acts) == ["start-now w1-tk", "start-now w2-tk"], acts)
            pg.evaluate("window.__acts.length = 0")
            pg.click('#p-ses tbody tr[data-key]', button="right")
            pg.click('#pmenu [data-p="interactive-2h"]')
            pg.wait_for_timeout(300)
            acts = pg.evaluate("window.__acts")
            check("priorities menu: 'higher for 2 hours' sets a timed session priority",
                  acts == ["level-of 11111111-2222-3333-4444-555555555555 session interactive h2"], acts)
            cells = pg.evaluate("[...document.querySelectorAll('#p-ses tbody tr td')].map((t) => t.textContent)")
            check("priorities: a session shows its project", len(cells) > 1 and cells[1] == "Dilay", cells)
            pg.click('#p-proj tbody tr[data-key]', button="right")
            pg.click('#pmenu [data-p="show"]')
            shown = pg.evaluate("[...document.querySelectorAll('#q tbody tr[data-id]')].map((t) => t.dataset.id)")
            check("priorities menu: 'show its runs' lists only the project's runs in the Queue tab", sorted(shown) == ["r1", "w1", "w2"], shown)
            pg.click("#focus-clear")
            shown = pg.evaluate("document.querySelectorAll('#q tbody tr[data-id]').length")
            check("show its runs: control - the chip's x shows every run again", shown == 4, shown)
        # columns
        fits = pg.evaluate("document.getElementById('q').scrollWidth <= document.getElementById('tab-queue').clientWidth + 1")
        check("columns: the queue table fits the window width", fits)
        has_grip = pg.evaluate("!!document.querySelector('#q th .grip')")
        check("columns: headings have a drag edge", has_grip)
        if has_grip:
            box = pg.evaluate("(() => { const g = document.querySelector('#q th.c-name .grip').getBoundingClientRect(); return [g.x + 2, g.y + 5]; })()")
            w0 = pg.evaluate("document.querySelector('#q th.c-name').getBoundingClientRect().width")
            pg.mouse.move(box[0], box[1]); pg.mouse.down(); pg.mouse.move(box[0] + 80, box[1]); pg.mouse.up()
            w1 = pg.evaluate("document.querySelector('#q th.c-name').getBoundingClientRect().width")
            saved = pg.evaluate("JSON.parse(localStorage.getItem('colW') || '{}').name")
            check("columns: dragging a heading's edge widens it and saves the width", w1 > w0 + 50 and saved and saved > w0 + 50, (w0, w1, saved))
            pg.click("#q thead th.c-ticket", button="right")
            pg.uncheck('#colmenu input[data-col="ticket"]')
            hid = pg.evaluate("getComputedStyle(document.querySelector('#q tbody td.c-ticket')).display")
            check("columns: a column hidden from the heading menu disappears", hid == "none", hid)
            reopen()
            kept = pg.evaluate("[getComputedStyle(document.querySelector('#q tbody td.c-ticket')).display, Math.round(document.querySelector('#q th.c-name').getBoundingClientRect().width)]")
            check("columns: hidden columns and widths are kept after reopening", kept[0] == "none" and abs(kept[1] - w1) < 3, kept)
            pg.click("#q thead th.c-name", button="right")
            pg.click('#colmenu [data-reset]')
            back = pg.evaluate("[getComputedStyle(document.querySelector('#q tbody td.c-ticket')).display, document.getElementById('q').style.width]")
            check("columns: 'reset columns' shows all and fits the window again", back == ["table-cell", "100%"], back)
        # text size
        has_fs = pg.evaluate("!!document.getElementById('fs-up')")
        check("text size: the window has A- / A+", has_fs)
        if has_fs:
            f0 = pg.evaluate("parseFloat(getComputedStyle(document.body).fontSize)")
            pg.click("#fs-up"); pg.click("#fs-up")
            f1 = pg.evaluate("parseFloat(getComputedStyle(document.body).fontSize)")
            reopen()
            f2 = pg.evaluate("parseFloat(getComputedStyle(document.body).fontSize)")
            check("text size: A+ enlarges the text and it is kept after reopening", f1 == f0 + 2 and f2 == f1, (f0, f1, f2))
            pg.keyboard.press("Control+0")
            f3 = pg.evaluate("parseFloat(getComputedStyle(document.body).fontSize)")
            check("text size: Ctrl+0 resets it", f3 == 13, f3)
        # CPU token limit
        has_tok = pg.evaluate("!!document.getElementById('tok')")
        check("tokens: the window has a CPU token limit box", has_tok)
        if has_tok:
            pg.evaluate("window.__acts.length = 0")
            pg.fill("#tok", "15"); pg.click("#tok-set")
            pg.wait_for_timeout(200)
            check("tokens: control - more than the logical processors is refused before anything is sent",
                  pg.evaluate("window.__acts.length") == 0 and "1 to 14" in pg.text_content("#msg"), pg.text_content("#msg"))
            pg.fill("#tok", "12"); pg.click("#tok-set")
            pg.wait_for_timeout(200)
            if pg.evaluate("document.getElementById('confirm').open"):
                pg.click("#c-yes")
            pg.wait_for_timeout(300)
            check("tokens: a limit within range is sent as set-tokens", pg.evaluate("window.__acts") == ["set-tokens  12"], pg.evaluate("window.__acts"))
        # damaged saved column settings: the window still loads (review 2026-12-17)
        for bad in ('{bad', 'null', '5'):
            pg.evaluate(f"localStorage.setItem('colW', {bad!r}); localStorage.setItem('colHidden', {bad!r})")
            pg.reload()
            pg.wait_for_timeout(300)
            # a top-level throw leaves colW unset (reading it then throws); a later refresh() call would hide that
            loaded = pg.evaluate("(() => { try { return typeof colW === 'object' && colW !== null && colHidden instanceof Set; }"
                                 " catch (e) { return false; } })()")
            check(f"saved columns damaged ({bad}): the window's script still loads", loaded)
        pg.close()
        br.close()
    srv.shutdown()
    print(f"\n{sum(res)}/{len(res)} passed")
    return 0 if all(res) else 1


if __name__ == "__main__":
    sys.exit(main())
