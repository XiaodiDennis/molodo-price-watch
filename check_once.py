"""
MOLODO price watcher (single-run).

How it works:
- Fetch product page HTML
- Parse current price (and optional compare-at/original price if available)
- Load previous state from a JSON file (state.json)
- If price changed, send a Telegram message
- Update state.json and exit

This script is designed for GitHub Actions schedule runs (no infinite loop).
"""

import json
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests
from bs4 import BeautifulSoup


STATE_FILE = "state.json"


@dataclass
class PriceInfo:
    currency: str
    price: float
    compare_at_price: Optional[float] = None  # original/strikethrough price if available
    in_stock: Optional[bool] = None


def to_float(text: str) -> Optional[float]:
    """Convert strings like '₴1,790.00' or '1,790.00' to float."""
    if text is None:
        return None
    s = re.sub(r"[^\d.,]", "", text).strip()
    if not s:
        return None

    # If both comma and dot exist, assume comma is thousands separator: "1,790.00"
    if "," in s and "." in s:
        s = s.replace(",", "")
    else:
        # If only comma exists, it might be decimal separator: "1790,00"
        if s.count(",") == 1 and s.count(".") == 0:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")

    try:
        return float(s)
    except ValueError:
        return None


def fetch_html(url: str, user_agent: str) -> str:
    """Fetch HTML with a realistic User-Agent."""
    headers = {
        "User-Agent": user_agent,
        "Accept-Language": "en-US,en;q=0.9,uk;q=0.8",
    }
    resp = requests.get(url, headers=headers, timeout=25)
    resp.raise_for_status()
    return resp.text


def parse_price_from_json_ld(soup: BeautifulSoup) -> Optional[PriceInfo]:
    """
    Try JSON-LD (common on Shopify): <script type="application/ld+json"> ... offers.price ...
    """
    scripts = soup.find_all("script", attrs={"type": "application/ld+json"})
    for sc in scripts:
        raw = sc.get_text(strip=True)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue

        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if not isinstance(item, dict):
                continue
            offers = item.get("offers")
            if not isinstance(offers, dict):
                continue

            price = offers.get("price")
            currency = offers.get("priceCurrency")
            availability = offers.get("availability")

            in_stock = None
            if isinstance(availability, str):
                in_stock = "InStock" in availability

            if price is not None and currency:
                try:
                    return PriceInfo(currency=str(currency), price=float(price), in_stock=in_stock)
                except Exception:
                    continue

    return None


def parse_price_from_meta(soup: BeautifulSoup) -> Optional[PriceInfo]:
    """
    Try meta tags sometimes present:
      <meta property="product:price:amount" content="1790.00">
      <meta property="product:price:currency" content="UAH">
    """
    meta_price = soup.find("meta", attrs={"property": "product:price:amount"})
    meta_currency = soup.find("meta", attrs={"property": "product:price:currency"})
    if meta_price and meta_currency:
        price = to_float(meta_price.get("content", ""))
        currency = (meta_currency.get("content") or "").strip()
        if price is not None and currency:
            return PriceInfo(currency=currency, price=price)
    return None


def parse_price_fallback_text(soup: BeautifulSoup) -> Optional[PriceInfo]:
    """
    Last resort: search page text for UAH-like pattern '₴1,790.00'.
    This is less stable than structured data.
    """
    text = soup.get_text(" ", strip=True)
    m = re.search(r"(₴\s?[\d,]+(?:\.\d{2})?)", text)
    if not m:
        return None
    price = to_float(m.group(1))
    if price is None:
        return None
    return PriceInfo(currency="UAH", price=price)


def get_price(url: str, user_agent: str) -> PriceInfo:
    """Fetch and parse price info from the product page."""
    html = fetch_html(url, user_agent)
    soup = BeautifulSoup(html, "html.parser")

    info = parse_price_from_json_ld(soup)
    if info:
        return info

    info = parse_price_from_meta(soup)
    if info:
        return info

    info = parse_price_fallback_text(soup)
    if info:
        return info

    raise RuntimeError("Failed to parse price from HTML. The page may be dynamic or protected.")


def load_state() -> Dict[str, Any]:
    """Load state from local JSON file (persisted via GitHub Actions cache)."""
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: Dict[str, Any]) -> None:
    """Save state to local JSON file."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def money(currency: str, value: float) -> str:
    """Format money for message."""
    cur = currency.upper()
    if cur == "UAH":
        return f"₴{value:,.2f}"
    return f"{cur} {value:,.2f}"


def send_telegram(token: str, chat_id: str, text: str) -> None:
    """Send message to Telegram chat."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": False,
    }
    r = requests.post(url, json=payload, timeout=20)
    r.raise_for_status()


def main() -> int:
    # Read configuration from environment (GitHub Actions Secrets)
    bot_token = (os.getenv("TG_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TG_CHAT_ID") or "").strip()
    product_url = (os.getenv("PRODUCT_URL") or "").strip()

    user_agent = (os.getenv("USER_AGENT") or "").strip()
    if not user_agent:
        user_agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"

    if not bot_token or not chat_id or not product_url:
        print("Missing TG_BOT_TOKEN / TG_CHAT_ID / PRODUCT_URL env vars.", file=sys.stderr)
        return 2

    state = load_state()
    key = f"price::{product_url}"
    prev = state.get(key)

    current = get_price(product_url, user_agent)

    # If first run: store state but do NOT notify (avoid noise)
    if prev is None:
        state[key] = {
            "currency": current.currency,
            "price": current.price,
            "compare_at_price": current.compare_at_price,
            "in_stock": current.in_stock,
        }
        save_state(state)
        print(f"Initialized state: {money(current.currency, current.price)}")
        return 0

    prev_price = float(prev.get("price", 0.0))
    changed = abs(current.price - prev_price) > 0.0001

    if changed:
        lines = [
            "MOLODO price alert",
            f"URL: {product_url}",
            f"Now: {money(current.currency, current.price)}",
            f"Prev: {money(current.currency, prev_price)}",
        ]
        diff = current.price - prev_price
        direction = "↑" if diff > 0 else "↓"
        lines.append(f"Change: {direction} {money(current.currency, abs(diff))}")

        if current.in_stock is not None:
            lines.append(f"Stock: {'in stock' if current.in_stock else 'out of stock'}")

        msg = "\n".join(lines)
        send_telegram(bot_token, chat_id, msg)
        print("Notified.")

        # Update state after notification
        state[key] = {
            "currency": current.currency,
            "price": current.price,
            "compare_at_price": current.compare_at_price,
            "in_stock": current.in_stock,
        }
        save_state(state)
    else:
        print(f"No change: {money(current.currency, current.price)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

