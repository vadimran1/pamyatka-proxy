"""Local UI regression checks; no production requests or writes.

Run: python -m pip install playwright
     python -m playwright install chromium
     python tests/test_mobile_layout.py
Optional: set ONYX_CHROMIUM_PATH to an installed Chromium binary.
"""
import ast
import json
import os
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "public"
ORIGIN = "https://onyx.test"
LONG_NAME = "ОченьДлинныйНикПользователя123456"
LONG_TEXT = "Предложение: " + "длинноеслово" * 8
STATUS = {"": "", "review": "На рассмотрении", "planned": "В планах",
          "done": "Сделано", "rejected": "Отклонено"}
POST = {"id": 1, "name": LONG_NAME, "text": LONG_TEXT, "ts": int(time.time()),
        "votes": 4, "voted": False, "status": "planned", "status_text": "В планах",
        "reply": LONG_TEXT, "comments": 1}


def auth_templates():
    """Extract templates without loading backend configuration or opening DB connections."""
    names = {"PAY_PAGE", "_STYLE", "CHOOSE_PAGE", "TG_PAGE", "PAGE"}
    values = {}
    def evaluate(expr):
        if isinstance(expr, ast.Constant):
            return expr.value
        if isinstance(expr, ast.Name):
            return values[expr.id]
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            return evaluate(expr.left) + evaluate(expr.right)
        raise ValueError("unexpected template expression")
    for node in ast.parse((ROOT / "api/auth.py").read_text()).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in names:
                values[name] = evaluate(node.value)
    pages = {
        "/choose": values["CHOOSE_PAGE"].replace("{qs}", "web=1&next=home"),
        "/telegram": values["TG_PAGE"].replace("{link}", "https://t.me/example_bot").replace("{n}", "test"),
        "/pay": values["PAY_PAGE"].replace("{days}", "30").replace("{price}", "150").replace("{uid}", "123456789012345678"),
        "/result": values["PAGE"].replace("{title}", "Вход выполнен").replace("{text}", LONG_TEXT),
    }
    return pages


class MobileLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        opts = {"executable_path": os.environ["ONYX_CHROMIUM_PATH"]} if os.environ.get("ONYX_CHROMIUM_PATH") else {}
        cls.browser = cls.playwright.chromium.launch(**opts)
        cls.templates = auth_templates()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def page(self, width, height, scale=1, signed_in=False, plans_enabled=False):
        context = self.browser.new_context(viewport={"width": width, "height": height},
                                           is_mobile=width < 768 or height <= 480, has_touch=width < 768 or height <= 480,
                                           device_scale_factor=2, reduced_motion="reduce")
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(6000)
        def route(r):
            url = urlparse(r.request.url)
            step = parse_qs(url.query).get("step", [""])[0]
            # Everything is read-only and mocked; no requests leave this test browser.
            if url.path == "/auth":
                user = {"name": LONG_NAME, "uid": "123456789012345678", "can_link": "telegram"} if signed_in else {}
                status = {"price": 150, "days": 30}
                if plans_enabled:
                    status["plans"] = [
                        {"id":"month","label":"30 дней","rub":150,"days":30},
                        {"id":"quarter","label":"3 месяца (90 дней)","rub":399,"days":90},
                        {"id":"year","label":"Год (365 дней)","rub":1490,"days":365},
                    ]
                data = {"me": user, "status": status, "tg_poll": {"ok": False}}.get(step, {})
            elif url.path == "/forum":
                data = {"list": {"posts": [POST], "statuses": STATUS}, "admin": {"admin": signed_in},
                        "comments": {"comments": [{"name": LONG_NAME, "ts": POST["ts"], "text": LONG_TEXT, "cid": "c1"}]}}.get(step, {})
            elif url.path.endswith("manifest.json"):
                data = {"app": {"version": "6.19"}}
            elif url.path in self.templates:
                return r.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.templates[url.path])
            else:
                path = PUBLIC / (url.path.lstrip("/") or "index.html")
                if url.hostname == "onyx.test" and path.is_file():
                    return r.fulfill(path=path)
                return r.fulfill(status=404, body="Not found")
            r.fulfill(status=200, content_type="application/json", body=json.dumps(data, ensure_ascii=False))
        page.route("**/*", route)
        if scale != 1:
            # Simulate enlarged default font using an early stylesheet, not viewport zoom restrictions.
            page.add_init_script(f"document.addEventListener('DOMContentLoaded', () => {{document.documentElement.style.fontSize = '{scale * 100}%';}})")
        return page

    def no_overflow(self, page):
        dimensions = page.evaluate("""() => ({width: document.documentElement.clientWidth,
                      scroll: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth)})""")
        self.assertLessEqual(dimensions["scroll"], dimensions["width"] + 1, dimensions)

    def on_screen(self, page, selector):
        element = page.locator(selector).first
        box = element.bounding_box()
        self.assertIsNotNone(box, selector)
        self.assertGreaterEqual(box["x"], -1, selector)
        self.assertLessEqual(box["x"] + box["width"], page.evaluate("document.documentElement.clientWidth") + 1, selector)

    def test_home(self):
        for width, height, scale in [(320,640,1), (360,800,1), (375,667,1), (390,844,1), (430,932,1),
                                     (768,1024,1), (1024,768,1), (1440,900,1), (320,640,1.5), (320,640,2), (390,844,2), (768,1024,1.5),
                                     (844,390,1)]:
            with self.subTest(width=width, height=height, scale=scale):
                page = self.page(width, height, scale, signed_in=True)
                page.goto(ORIGIN, wait_until="domcontentloaded")
                page.locator("#acct .who").wait_for()
                page.locator(".post").wait_for()
                page.locator(".acts button").first.click(force=True)
                page.locator(".cform").wait_for()
                self.no_overflow(page)
                for selector in (".nav .download", "#acct .who", "#acct a[href='/auth?step=link']", ".price.pro .cta", ".cform input:not(.hp)", ".cform button", ".post"):
                    self.on_screen(page, selector)
                if width <= 1100:
                    menu = page.locator(".nav-menu-toggle")
                    menu.click(force=True)
                    self.assertEqual(menu.get_attribute("aria-expanded"), "true")
                    for i in range(page.locator("#site-links a").count()):
                        self.assertTrue(page.locator("#site-links a").nth(i).is_visible())
                    self.no_overflow(page)
                    page.locator("#site-links a[href='#pricing']").click(force=True)
                    self.assertEqual(menu.get_attribute("aria-expanded"), "false")
                else:
                    self.assertTrue(page.locator("#site-links a").first.is_visible())
                self.assertEqual(page.locator(".price.pro .cta").get_attribute("href"), "/auth?step=buy")
                page.close()

    def test_plan_selector(self):
        for width, height, scale in [(320,640,1),(390,844,2),(1440,900,1)]:
            with self.subTest(width=width,scale=scale):
                page = self.page(width,height,scale,plans_enabled=True)
                page.goto(ORIGIN,wait_until="domcontentloaded")
                page.locator("#plan-picker").wait_for()
                for plan, rub, days in [("month",150,30),("quarter",399,90),("year",1490,365)]:
                    page.locator(f'input[name=pro-plan][value={plan}]').check(force=True)
                    self.assertEqual(page.locator("#price").inner_text(),str(rub))
                    self.assertEqual(page.locator("#plan-days").inner_text(),str(days))
                    self.assertEqual(page.locator("#buy-pro").get_attribute("href"),f"/auth?step=buy&plan={plan}")
                    self.on_screen(page,"#buy-pro")
                    self.no_overflow(page)
                page.close()

    def test_guest_login_and_gallery(self):
        page = self.page(320, 640)
        page.goto(ORIGIN, wait_until="domcontentloaded")
        self.assertTrue(page.locator("#acct a").is_visible())
        self.on_screen(page, "#acct a")
        page.locator(".gallery img").first.click(force=True)
        page.locator(".lightbox img").wait_for()
        self.on_screen(page, ".lightbox img")
        page.locator(".lightbox").click(force=True)
        self.assertEqual(page.locator(".lightbox").count(), 0)
        self.no_overflow(page)

    def test_auth_and_legal(self):
        for width, height, scale in [(320,640,1), (320,640,2), (390,844,2), (844,390,1)]:
            page = self.page(width, height, scale)
            for path in ("/choose", "/telegram", "/pay", "/result", "/terms.html", "/privacy.html"):
                with self.subTest(path=path, width=width, scale=scale):
                    page.goto(ORIGIN + path, wait_until="domcontentloaded")
                    self.assertTrue(page.locator("meta[name='viewport']").count())
                    self.no_overflow(page)
                    self.on_screen(page, ".c" if path in self.templates else "main")
                    if path == "/pay":
                        self.assertTrue(page.get_by_text("Оплатить через Platega").is_visible())
                        self.assertTrue(page.locator("a[href='/terms.html']").is_visible())
                        self.assertTrue(page.locator("a[href='/privacy.html']").is_visible())
            page.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
