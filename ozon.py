"""Получение цены и наличия с Ozon: curl_cffi, при неудаче — Chromium (Playwright)."""
import html
import json
import logging
import os
import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from curl_cffi.requests import AsyncSession
from playwright.async_api import async_playwright

log = logging.getLogger("ozon")
PROXY_URL = os.getenv("PROXY_URL") or None
# Виджеты самого товара: в рекомендациях тоже бывает «осталось N», их не берём
STOCK_WIDGETS = ("webSale", "webAddToCart", "webPrice", "webMarketingLabels", "webBigPromo")
STOCK_RE = (
    r"(\d+)\s*(?:шт\.?|единиц\w*|штук\w*)\s+остал",
    r"[Оо]стал\w+\s+(\d+)\s*(?:шт|единиц|штук)",
)


@dataclass
class Product:
    available: bool
    price: float | None
    quantity: int | None


def _money(value) -> float | None:
    cleaned = re.sub(r"[^\d,.]", "", str(value or "")).replace(",", ".").strip(".")
    try:
        return float(cleaned) or None
    except ValueError:
        return None


def parse(widgets: dict[str, str], ld_json: list[str]) -> Product:
    """widgets: {имя виджета: JSON-строка}, ld_json: блоки schema.org."""
    price, available, raw_price = None, None, ""

    for name, raw in widgets.items():
        if name.startswith("webPrice") and not name.startswith("webPriceDecreased"):
            data = json.loads(raw)
            raw_price = str(data.get("price") or data.get("cardPrice") or "")
            price = _money(raw_price)
            available = data.get("isAvailable", price is not None)
            break

    if any(n.startswith("webOutOfStock") for n in widgets):
        available = False

    for block in ld_json:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "Product":
            continue
        offer = data.get("offers") or {}
        if price is None:
            price = _money(offer.get("price"))
            raw_price = str(offer.get("priceCurrency", ""))
        if available is None and offer.get("availability"):
            available = "InStock" in offer["availability"]

    # Страница антибота не должна превратиться в «товара нет»
    if available is None or (available and price is None):
        raise ValueError("на странице нет данных о товаре (антибот или новая вёрстка)")
    if "RUB" in raw_price or "₽" in raw_price:
        raise ValueError("Ozon отдал цену в RUB, а не в BYN: смените регион или прокси")

    quantity = None
    if available:
        text = " ".join(v for k, v in widgets.items() if k.startswith(STOCK_WIDGETS))
        text = re.sub(r"\\u2009|\\u00a0", " ", text)
        for pattern in STOCK_RE:
            if match := re.search(pattern, text):
                quantity = int(match.group(1))
                break

    return Product(bool(available), price, quantity)


async def _fetch_api(url: str) -> Product:
    """Быстрый путь: внутренний JSON API с TLS-отпечатком Chrome."""
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    async with AsyncSession(impersonate="chrome", proxy=PROXY_URL, timeout=30) as s:
        await s.get(url)  # прогрев: получаем cookies
        r = await s.get(
            f"{base}/api/entrypoint-api.bx/page/json/v2?url={quote(parts.path, safe='')}"
        )
        r.raise_for_status()
        data = r.json()
    ld = [x.get("innerHTML", "") for x in data.get("seo", {}).get("script", [])]
    return parse(data.get("widgetStates", {}), ld)


def _proxy_for_browser():
    if not PROXY_URL:
        return None
    p = urlsplit(PROXY_URL)
    return {
        "server": f"{p.scheme}://{p.hostname}:{p.port}",
        "username": unquote(p.username or ""),
        "password": unquote(p.password or ""),
    }


async def _fetch_browser(url: str) -> Product:
    """Надёжный путь: браузер сам проходит JS-проверку."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            proxy=_proxy_for_browser(),
            args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"],
        )
        try:
            major = browser.version.split(".")[0]
            context = await browser.new_context(
                locale="ru-RU",
                timezone_id="Europe/Minsk",
                user_agent=f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36",
            )
            page = await context.new_page()

            async def filter_route(route):  # экономим память на 512 МБ
                if route.request.resource_type in ("image", "media", "font"):
                    await route.abort()
                else:
                    await route.continue_()

            await page.route("**/*", filter_route)
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_selector(
                '[id^="state-webPrice"], [id^="state-webOutOfStock"]',
                state="attached", timeout=45_000,
            )
            content = await page.content()
        finally:
            await browser.close()

    # атрибут data-state бывает и в одинарных, и в двойных кавычках
    widgets = {
        name: html.unescape(state)
        for name, _, state in re.findall(
            r'''id="state-([^"]+)"[^>]*?data-state=(["'])(.*?)\2''', content, re.S
        )
    }
    ld = re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', content, re.S)
    return parse(widgets, ld)


async def fetch_product(url: str) -> Product:
    try:
        return await _fetch_api(url)
    except Exception as e:
        log.warning("API не сработал (%s), запускаю браузер", e)
        return await _fetch_browser(url)
