"""Check the variant-level stock of two DPA products."""

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class Product:
    name: str
    slug: str
    product_id: str

    @property
    def url(self):
        return f"https://dpa69.com/product/five-pawns-{self.slug}-salt/"


PRODUCTS = (
    Product("Grandmaster 王牌大师", "grandmaster", "17604"),
    Product("Castle Long 千里单骑", "castle-long", "17595"),
)
STRENGTHS = ("30MG", "50MG")
AVAILABLE = "有货"
SOLD_OUT = "无货"
UNAVAILABLE = "暂不可购买"
UNKNOWN = "未知"


class VariationFormParser(HTMLParser):
    def __init__(self, product_id):
        super().__init__()
        self.product_id = product_id
        self.payloads = []

    def handle_starttag(self, tag, attrs):
        if tag == "form":
            form = dict(attrs)
            if form.get("data-product_id") == self.product_id:
                if "data-product_variations" in form:
                    self.payloads.append(form["data-product_variations"])


def check_variation(variant):
    if variant.get("is_in_stock") is False:
        return SOLD_OUT

    flags = ("is_in_stock", "is_purchasable", "variation_is_active",
             "variation_is_visible", "backorders_allowed")
    if any(type(variant.get(flag)) is not bool for flag in flags):
        return UNKNOWN

    if not all(variant[flag] for flag in flags[1:4]):
        return UNAVAILABLE

    availability = variant.get("availability_html")
    if not isinstance(availability, str):
        return UNKNOWN
    if "out-of-stock" in availability or "available-on-backorder" in availability:
        return UNAVAILABLE
    if variant["backorders_allowed"] and "in-stock" not in availability:
        # WooCommerce can report is_in_stock=True for backorders.
        return UNKNOWN
    return AVAILABLE


def parse_stock(html, product):
    parser = VariationFormParser(product.product_id)
    parser.feed(html)
    if len(parser.payloads) != 1 or not parser.payloads[0]:
        raise ValueError("页面中缺少唯一的商品规格表单")
    variations = json.loads(parser.payloads[0])
    if not isinstance(variations, list) or not variations:
        raise ValueError("页面未内嵌规格库存数据")

    by_strength = {strength: [] for strength in STRENGTHS}
    for variant in variations:
        if not isinstance(variant, dict):
            continue
        attrs = variant.get("attributes")
        if isinstance(attrs, dict):
            strength = str(attrs.get("attribute_mg", "")).strip().upper()
            if strength in by_strength:
                by_strength[strength].append(variant)

    return {
        strength: check_variation(matches[0]) if len(matches) == 1 else UNKNOWN
        for strength, matches in by_strength.items()
    }


def fetch_stock(product):
    request = Request(product.url, headers={
        "User-Agent": "DPAStockMonitor/1.0 (daily inventory check)",
        "Accept": "text/html",
        "Cache-Control": "no-cache",
    })
    with urlopen(request, timeout=25) as response:
        expected = urlsplit(product.url)
        actual = urlsplit(response.url)
        if (actual.scheme, actual.netloc, actual.path.rstrip("/")) != (
            expected.scheme, expected.netloc, expected.path.rstrip("/")
        ):
            raise ValueError("商品请求被重定向到其他页面")
        html = response.read().decode(response.headers.get_content_charset() or "utf-8")
    return parse_stock(html, product)


def fetch_stock_with_retry(product):
    try:
        return fetch_stock(product)
    except HTTPError as error:
        if not 500 <= error.code < 600:
            raise
    except (URLError, TimeoutError, ConnectionError, HTTPException):
        pass

    print(f"{product.name} 请求暂时失败，重试一次", file=sys.stderr)
    time.sleep(2)
    return fetch_stock(product)


def send_bark(token, title, body, **options):
    request = Request(
        f"https://api.day.app/{quote(token, safe='')}/",
        data=json.dumps({
            "title": title,
            "body": body,
            "group": "DPA 库存监控",
            **options,
        }, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            result = json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Bark 请求失败（HTTP {error.code}）") from None
    except (OSError, HTTPException, ValueError):
        raise RuntimeError("Bark 连接失败或响应格式异常") from None
    if not isinstance(result, dict) or result.get("code") != 200:
        raise RuntimeError("Bark 未确认接收推送")


def notification_body(results, checked_at):
    sections = [checked_at]
    for product, strength, status in results:
        sections.append(f"{product.name} · {strength} · {status}\n{product.url}")
    return "\n\n".join(sections)


def notify_restock(token, results, checked_at, state_path):
    try:
        saved = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = []
    if not isinstance(saved, list) or not all(isinstance(item, str) for item in saved):
        raise ValueError("库存通知缓存格式异常")
    alerted = set(saved)
    restocked = {}
    for product, strength, status in results:
        key = f"{product.product_id}:{strength}"
        if status in (SOLD_OUT, UNAVAILABLE):
            alerted.discard(key)
        elif status == AVAILABLE and key not in alerted:
            restocked[key] = (product, strength, status)

    try:
        if restocked:
            send_bark(token, "DPA 烟油到货", notification_body(restocked.values(), checked_at),
                      isArchive=1)
            alerted.update(restocked)
            print(f"已推送 {len(restocked)} 个到货规格")
    finally:
        temp_path = state_path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(sorted(alerted)), encoding="utf-8")
        temp_path.replace(state_path)
        if output_file := os.getenv("GITHUB_OUTPUT"):
            with open(output_file, "a", encoding="utf-8") as output:
                output.write("save_state=true\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    notification = parser.add_mutually_exclusive_group()
    notification.add_argument("--notify", type=Path, metavar="STATE_FILE",
                              help="发送 Bark 到货通知并保存状态")
    notification.add_argument("--test-bark", action="store_true", help="推送本次库存摘要")
    args = parser.parse_args()
    beijing = timezone(timedelta(hours=8))
    checked_at = datetime.now(beijing).strftime("%Y-%m-%d %H:%M（北京时间）")
    results = []
    for product in PRODUCTS:
        try:
            stocks = fetch_stock_with_retry(product)
        except (OSError, HTTPException, ValueError) as error:
            print(f"{product.name} 检查失败：{error}", file=sys.stderr)
            stocks = dict.fromkeys(STRENGTHS, UNKNOWN)
        results.extend((product, strength, status) for strength, status in stocks.items())

    summary = [f"## DPA 库存 · {checked_at}", "", "| 商品 | 规格 | 库存 |",
               "| --- | --- | --- |"]
    for product, strength, status in results:
        summary.append(f"| [{product.name}]({product.url}) | {strength} | {status} |")
    report = "\n".join(summary) + "\n"
    print(report)
    if summary_file := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary_file, "a", encoding="utf-8") as summary_output:
            summary_output.write(report)

    unknown = [row for row in results if row[2] == UNKNOWN]
    has_error = bool(unknown)
    if args.notify or args.test_bark:
        token = os.getenv("BARK_TOKEN", "").strip()
        if not token:
            print("未设置 BARK_TOKEN", file=sys.stderr)
            return 1
        try:
            if args.notify:
                notify_restock(token, results, checked_at, args.notify)
            if unknown:
                send_bark(token, "⚠️ DPA 库存检查失败",
                          notification_body(unknown, checked_at) + "\n\n详情见 GitHub Actions 日志。",
                          level="timeSensitive")
            elif args.test_bark:
                send_bark(token, "DPA 库存监控测试", notification_body(results, checked_at),
                          isArchive=1)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"到货通知处理失败：{error}", file=sys.stderr)
            has_error = True
    return int(has_error)


if __name__ == "__main__":
    sys.exit(main())
