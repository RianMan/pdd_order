#!/usr/bin/env python3
"""Extract likely business APIs from captured traffic."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit


STATIC_TYPES = {"image", "script", "stylesheet", "font", "media"}
STATIC_HOST_MARKERS = ("pddpic.com", "static")
IMPORTANT_TERMS = (
    "order",
    "orders",
    "orderSn",
    "order_sn",
    "aftersales",
    "after_sales",
    "refund",
    "detail",
    "list",
    "shipping",
    "logistics",
    "260610",
    "260611",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Analyze captured PDD traffic.")
    parser.add_argument("shop", nargs="?", default="shop01")
    parser.add_argument("--file", type=Path)
    parser.add_argument("--captures-dir", type=Path, default=Path("captures"))
    return parser.parse_args()


def latest_capture(captures_dir: Path, shop: str) -> Path:
    files = sorted((captures_dir / shop).glob("api-calls-*.json"))
    if not files:
        raise SystemExit(f"没有找到采集文件：{captures_dir / shop}")
    return files[-1]


def is_business(row: dict) -> bool:
    resource_type = row.get("resource_type")
    if resource_type in STATIC_TYPES:
        return False
    url = row.get("url") or ""
    host = urlsplit(url).netloc
    if any(marker in host for marker in STATIC_HOST_MARKERS) and resource_type != "fetch":
        return False
    return True


def is_important(row: dict) -> bool:
    haystack = "\n".join(
        str(row.get(key) or "")
        for key in ("url", "post_data", "response_body")
    ).lower()
    return any(term.lower() in haystack for term in IMPORTANT_TERMS)


def short(value: str | None, limit: int = 600) -> str:
    if not value:
        return ""
    value = value.replace("\n", " ")
    if len(value) <= limit:
        return value
    return value[:limit] + f"... <trimmed {len(value) - limit} chars>"


def main() -> int:
    args = parse_args()
    path = args.file or latest_capture(args.captures_dir, args.shop)
    rows = json.loads(path.read_text(encoding="utf-8"))
    business = [row for row in rows if is_business(row)]
    important = [row for row in business if is_important(row)]

    print(f"采集文件: {path}")
    print(f"总请求: {len(rows)}")
    print(f"业务请求: {len(business)}")
    print(f"疑似订单/售后请求: {len(important)}")

    print("\n业务接口:")
    for index, row in enumerate(business, 1):
        parts = urlsplit(row["url"])
        print(
            f"{index:03d} {row.get('method', ''):>4} "
            f"{str(row.get('status')):>3} {row.get('resource_type', ''):<8} "
            f"{parts.netloc}{parts.path}"
        )
        if row.get("post_data"):
            print(f"     body: {short(row.get('post_data'), 300)}")

    if important:
        print("\n疑似订单/售后接口详情:")
        for index, row in enumerate(important, 1):
            parts = urlsplit(row["url"])
            print(
                f"\n#{index} {row.get('method')} {row.get('status')} "
                f"{parts.netloc}{parts.path}"
            )
            if row.get("post_data"):
                print(f"body: {short(row.get('post_data'))}")
            if row.get("response_body"):
                print(f"resp: {short(row.get('response_body'))}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
