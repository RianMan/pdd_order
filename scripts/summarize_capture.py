#!/usr/bin/env python3
"""Summarize captured PDD API calls and highlight order-like endpoints."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit


ORDER_KEYWORDS = (
    "order",
    "orders",
    "trade",
    "mall_order",
    "order_sn",
    "ordersn",
    "after_sale",
    "shipping",
    "logistics",
    "/orders/list",
    "/orders/detail",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Summarize captured PDD API calls.")
    parser.add_argument("--shop", help="店铺标识，例如 shop01")
    parser.add_argument("--file", type=Path, help="指定 api-calls-*.json 文件")
    parser.add_argument(
        "--captures-dir",
        type=Path,
        default=Path("captures"),
        help="采集目录，默认 captures",
    )
    parser.add_argument(
        "--contains",
        help="在 URL、请求体、响应摘要中搜索指定文本，例如订单号。",
    )
    return parser.parse_args()


def latest_capture(captures_dir: Path, shop: str | None) -> Path:
    search_dir = captures_dir / shop if shop else captures_dir
    files = sorted(search_dir.glob("**/api-calls-*.json"))
    if not files:
        raise SystemExit(f"没有找到采集文件：{search_dir}")
    return files[-1]


def endpoint_key(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.netloc}{parts.path}"


def is_order_like(url: str) -> bool:
    return any(keyword in url.lower() for keyword in ORDER_KEYWORDS)


def row_is_order_like(row: dict) -> bool:
    haystack = "\n".join(
        str(row.get(key) or "")
        for key in ("url", "post_data", "response_body")
    ).lower()
    return any(keyword in haystack for keyword in ORDER_KEYWORDS)


def main() -> int:
    args = parse_args()
    path = args.file or latest_capture(args.captures_dir, args.shop)
    rows = json.loads(path.read_text(encoding="utf-8"))

    endpoint_counts = Counter(endpoint_key(row["url"]) for row in rows)
    order_rows = [row for row in rows if row_is_order_like(row)]
    contains_rows = []
    if args.contains:
        needle = args.contains
        for row in rows:
            haystack = "\n".join(
                str(row.get(key) or "")
                for key in ("url", "post_data", "response_body")
            )
            if needle in haystack:
                contains_rows.append(row)

    print(f"采集文件: {path}")
    print(f"请求总数: {len(rows)}")
    print()
    print("接口汇总:")
    for endpoint, count in endpoint_counts.most_common(30):
        print(f"  {count:>4}  {endpoint}")

    print()
    if args.contains:
        print(f"包含 {args.contains} 的请求:")
        if not contains_rows:
            print("  暂未发现。")
        else:
            for row in contains_rows[:20]:
                status = row.get("status") or "-"
                print(f"  {row['method']:>4}  {status}  {endpoint_key(row['url'])}")
                if row.get("post_data"):
                    print(f"        body: {row['post_data'][:240]}")
        print()

    print()
    print("疑似订单相关接口:")
    if not order_rows:
        print("  暂未发现。请登录后进入订单页，并执行一次真实的订单搜索/筛选。")
        return 0

    seen: set[tuple[str, str]] = set()
    for row in order_rows:
        key = (row["method"], endpoint_key(row["url"]))
        if key in seen:
            continue
        seen.add(key)
        status = row.get("status") or "-"
        print(f"  {row['method']:>4}  {status}  {endpoint_key(row['url'])}")
        if row.get("post_data"):
            print(f"        body: {row['post_data'][:240]}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
