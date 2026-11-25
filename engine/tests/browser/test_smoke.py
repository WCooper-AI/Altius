"""Smoke test of the real interface in a headless browser: every page loads its ES modules and
draws without a script error or a failed request, and the main interactions work.

Opt-in, since it needs Playwright and its Chromium (``pip install playwright && playwright
install chromium``): ``ALTIUS_BROWSER=1 pytest tests/browser -q``. Skipped otherwise, and when
no browser can be started. It never takes screenshots. Everything runs on the built-in sample
market, so nothing is downloaded.
"""
import json
import os
import threading
import time
import urllib.request

import pytest

if os.environ.get("ALTIUS_BROWSER") != "1":
    pytest.skip("browser smoke test is opt-in: set ALTIUS_BROWSER=1", allow_module_level=True)
sync_api = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402

from tradealerts.web import create_app  # noqa: E402
from tradealerts.web.app import bind_socket  # noqa: E402

H = {"X-Requested-With": "tradealerts"}
TIMEOUT = 20_000  # ms for a page or a result to appear


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    ws = tmp_path_factory.mktemp("ws")
    (ws / "config.yaml").write_text("poll_minutes: 15\n", encoding="utf-8")
    sock = bind_socket("127.0.0.1", 0)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(ws / "config.yaml"), log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline:
            pytest.fail("server didn't start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(10)


@pytest.fixture(scope="module")
def seeded(base):
    """Two sample strategies (a portfolio needs two), one with a forward test running."""
    def post(path):
        req = urllib.request.Request(base + path, data=b"{}", method="POST",
                                     headers={**H, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    a, b = post("/api/strategies/sample")["id"], post("/api/strategies/sample")["id"]
    return {"a": a, "b": b, "run": post(f"/api/strategies/{a}/forward-test/start")["id"]}


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # no browser installed for Playwright
            pytest.skip(f"no browser for Playwright: {exc}")
        yield b
        b.close()


@pytest.fixture
def page(browser, base):
    """A fresh page that records every script error and failed request."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.add_init_script("try { localStorage.setItem('ta-live-market', 'sample'); } catch (_) {}")
    pg = ctx.new_page()
    pg.set_default_timeout(TIMEOUT)
    pg.problems = []
    pg.on("pageerror", lambda e: pg.problems.append(f"script error: {e}"))
    pg.on("console", lambda m: m.type == "error" and pg.problems.append(f"console: {m.text}"))
    pg.on("requestfailed", lambda r: pg.problems.append(f"request failed: {r.url} {r.failure}"))
    pg.on("response", lambda r: r.url.startswith(base) and r.status >= 400
          and pg.problems.append(f"HTTP {r.status}: {r.url}"))
    yield pg
    ctx.close()


def _open(page, base, hash_):
    page.goto(f"{base}/{hash_}")
    try:
        page.wait_for_selector("#main.enter")  # the router adds it once a page has drawn
    except sync_api.TimeoutError:
        pytest.fail(f"{hash_} never drew. Problems seen: {page.problems or 'none'}")
    page.wait_for_load_state("networkidle")
    assert page.locator("#main .error-box").count() == 0, page.locator("#main .error-box").first.inner_text()


PAGES = ["#/", "#/strategies", "#/s/{a}", "#/s/{a}/advanced", "#/history/{a}", "#/run/{run}", "#/markets",
         "#/journal", "#/activity", "#/portfolio", "#/compare", "#/news", "#/settings", "#/create", "#/new"]


@pytest.mark.parametrize("hash_", PAGES)
def test_page_draws_without_errors(page, base, seeded, hash_):
    _open(page, base, hash_.format(**seeded))
    assert page.problems == []


def test_backtest_runs_on_the_simple_strategy_page(page, base, seeded):
    _open(page, base, f"#/s/{seeded['a']}")
    page.get_by_role("button", name="Test on past prices").first.click()
    page.locator(".plain-results .result-lede").first.wait_for()
    assert page.problems == []


def test_backtest_runs_in_the_full_editor(page, base, seeded):
    _open(page, base, f"#/s/{seeded['a']}/advanced")
    page.get_by_role("button", name="Run backtest").first.click()
    page.get_by_text("How this was tested").first.wait_for()
    assert page.problems == []


def test_nodes_view_draws_and_alert_kinds_show(page, base, seeded):
    _open(page, base, f"#/s/{seeded['a']}/advanced")
    assert page.get_by_text("Alerts to send for this strategy").count() == 1
    assert page.locator(".alert-kinds input[type=checkbox], .check-row input[type=checkbox]").count() >= 7
    page.locator(".view-toggle").get_by_role("button", name="Nodes").click()
    page.locator(".node-canvas .node-title").first.wait_for()
    assert page.locator(".node-canvas .node-title").count() >= 3
    page.locator(".view-toggle").get_by_role("button", name="List").click()
    page.get_by_text("Alerts to send for this strategy").wait_for()
    assert page.problems == []


def test_run_page_compares_with_backtest(page, base, seeded):
    _open(page, base, f"#/run/{seeded['run']}")
    page.get_by_role("button", name="Compare with backtest").click()
    page.get_by_text("Backtest from").first.wait_for()
    assert page.problems == []


def test_dashboard_card_links_to_run(page, base, seeded):
    _open(page, base, "#/")
    page.locator(f"a[href='#/run/{seeded['run']}']").first.click()
    page.get_by_role("button", name="Compare with backtest").wait_for()
    assert page.problems == []
