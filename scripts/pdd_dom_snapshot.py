#!/usr/bin/env python3
"""Save DOM snapshots from open PDD merchant pages and extract visible orders."""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit


DEFAULT_DEBUG_PORT = 9222
DEFAULT_URL = "https://mms.pinduoduo.com/orders/list?msfrom=mms_sidenav"
MAC_CHROME_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
)
ORDER_STATUS_TERMS = (
    "退款成功",
    "退款中",
    "售后中",
    "售后关闭",
    "已发货",
    "待发货",
    "已完成",
    "已取消",
    "待付款",
)
REFUND_STATUS_TERMS = (
    "退款成功",
    "退款中",
    "售后中",
    "售后关闭",
    "商家同意退款",
    "待商家处理",
    "待买家退货",
    "待平台处理",
    "平台处理中",
    "已撤销",
    "已拒绝",
)


SNAPSHOT_JS = r"""
() => {
  const norm = (value) => (value || '').replace(/[ \t\r\f\v]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
  const oneLine = (value) => norm(value).replace(/\s+/g, ' ').trim();
  const tableRows = Array.from(document.querySelectorAll('table')).map((table, tableIndex) => ({
    tableIndex,
    text: norm(table.innerText || table.textContent || ''),
    rows: Array.from(table.querySelectorAll('tr')).map((tr, rowIndex) => ({
      rowIndex,
      text: norm(tr.innerText || tr.textContent || ''),
      cells: Array.from(tr.children).map((cell, cellIndex) => ({
        cellIndex,
        tag: cell.tagName,
        text: norm(cell.innerText || cell.textContent || ''),
        colspan: cell.getAttribute('colspan'),
        rowspan: cell.getAttribute('rowspan')
      }))
    }))
  }));

  return {
    url: location.href,
    title: document.title,
    capturedAt: new Date().toISOString(),
    text: norm(document.body ? document.body.innerText : ''),
    html: document.documentElement ? document.documentElement.outerHTML : '',
    tables: tableRows,
    links: Array.from(document.querySelectorAll('a')).slice(0, 500).map((link, index) => ({
      index,
      text: oneLine(link.innerText || link.textContent || ''),
      href: link.href || '',
      tracking: link.getAttribute('data-tracking') || '',
      trackingViewId: link.getAttribute('data-tracking-click-viewid') || ''
    })).filter((link) => link.text || link.href),
    buttons: Array.from(document.querySelectorAll('button,[role="button"],a')).slice(0, 800).map((button, index) => ({
      index,
      text: oneLine(button.innerText || button.textContent || ''),
      tag: button.tagName,
      tracking: button.getAttribute('data-tracking') || '',
      trackingViewId: button.getAttribute('data-tracking-click-viewid') || ''
    })).filter((button) => button.text),
    inputs: Array.from(document.querySelectorAll('input,textarea,select')).slice(0, 300).map((input, index) => ({
      index,
      tag: input.tagName,
      type: input.getAttribute('type') || '',
      name: input.getAttribute('name') || '',
      placeholder: input.getAttribute('placeholder') || '',
      value: input.value || '',
      ariaLabel: input.getAttribute('aria-label') || ''
    }))
  };
}
"""

OPEN_REFUND_JS = r"""
() => {
  const isVisible = (element) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const candidates = Array.from(document.querySelectorAll('a,button,[role="button"],span'))
    .filter((element) => (element.innerText || element.textContent || '').trim() === '退款成功')
    .filter(isVisible);
  const target = candidates.find((element) => element.tagName === 'A') || candidates[0];
  if (!target) {
    return { clicked: false, reason: '未找到可见的“退款成功”入口' };
  }
  target.scrollIntoView({ block: 'center', inline: 'center' });
  target.click();
  return { clicked: true, text: (target.innerText || target.textContent || '').trim(), tag: target.tagName };
}
"""


@dataclass
class ExtractedOrder:
    order_sn: str
    deal_time: str | None = None
    status: str | None = None
    goods_name: str | None = None
    goods_id: str | None = None
    sku: str | None = None
    quantity: str | None = None
    goods_total: str | None = None
    received_amount: str | None = None
    buyer: str | None = None
    express_company: str | None = None
    tracking_no: str | None = None
    raw_text: str | None = None
    raw_rows: list[str] = field(default_factory=list)


@dataclass
class ExtractedRefund:
    page_url: str
    aftersales_id: str | None = None
    order_sn: str | None = None
    aftersales_type: str | None = None
    status: str | None = None
    refund_amount: str | None = None
    apply_reason: str | None = None
    apply_desc: str | None = None
    apply_time: str | None = None
    success_time: str | None = None
    ship_express_company: str | None = None
    ship_tracking_no: str | None = None
    return_express_company: str | None = None
    return_tracking_no: str | None = None
    goods_name: str | None = None
    goods_id: str | None = None
    raw_text: str | None = None
    fields: dict[str, str] = field(default_factory=dict)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Capture DOM snapshots from PDD pages.")
    parser.add_argument("shop", nargs="?", default="shop01", help="店铺标识，默认 shop01")
    parser.add_argument("--port", type=int, default=DEFAULT_DEBUG_PORT, help="CDP 端口，默认 9222")
    parser.add_argument("--output-dir", type=Path, help="输出目录，默认 captures/<shop>")
    parser.add_argument("--profile-dir", type=Path, help="配合 --launch 使用的 Chrome 用户目录，默认 .chrome-profiles/<shop>")
    parser.add_argument("--launch", action="store_true", help="如果 9222 没有 Chrome，就启动一个带监听端口的 Chrome")
    parser.add_argument("--interactive", action="store_true", help="打开页面后等待你按回车，再保存 DOM")
    parser.add_argument("--open-refund", action="store_true", help="按回车后自动点击当前订单列表里的“退款成功”，再保存详情页 DOM")
    parser.add_argument("--match", default="mms.pinduoduo.com", help="只保存 URL 包含该文本的页面")
    parser.add_argument("--url", action="append", default=[], help="先在受监听 Chrome 中打开该 URL，再保存 DOM，可重复传入")
    parser.add_argument("--wait", type=float, default=3.0, help="打开 URL 后等待秒数，默认 3 秒")
    parser.add_argument("--list-pages", action="store_true", help="打印当前 CDP Chrome 能看到的标签页 URL")
    parser.add_argument("--html-file", type=Path, help="解析一个已保存/粘贴的 HTML 文件，不连接 Chrome")
    parser.add_argument("--no-html", action="store_true", help="不保存完整 HTML，只保存文本和结构化 JSON")
    return parser.parse_args()


def cdp_available(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def find_chrome() -> str:
    for candidate in MAC_CHROME_PATHS:
        if Path(candidate).exists():
            return candidate
    raise SystemExit("没有找到 Google Chrome。请确认已安装 Chrome。")


def launch_chrome(port: int, profile_dir: Path) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [
            find_chrome(),
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--new-window",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    for _ in range(30):
        if cdp_available(port):
            return
        time.sleep(0.5)

    raise SystemExit(f"Chrome 已启动，但没有连上 CDP 端口 {port}。")


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[ \t\r\f\v]+", " ", value).strip()


def html_to_text(markup: str) -> str:
    markup = re.sub(r"(?i)<\s*(br|/div|/p|/tr|/td|/th|/li)\b[^>]*>", "\n", markup)
    markup = re.sub(r"(?is)<script\b.*?</script>", "\n", markup)
    markup = re.sub(r"(?is)<style\b.*?</style>", "\n", markup)
    text = re.sub(r"(?s)<[^>]+>", "", markup)
    text = html.unescape(text)
    lines = [normalize_text(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def first_match(pattern: str, text: str) -> str | None:
    match = re.search(pattern, text, flags=re.I)
    return match.group(1).strip() if match else None


def query_value(url: str, key: str) -> str | None:
    values = parse_qs(urlsplit(url).query).get(key)
    return values[0] if values else None


def extract_status(text: str) -> str | None:
    found = []
    for term in ORDER_STATUS_TERMS:
        if term in text and term not in found:
            found.append(term)
    return "，".join(found) if found else None


def extract_refund_status(text: str) -> str | None:
    timeline_status = first_match(
        r"(退款成功|退款中|售后关闭|已拒绝|已撤销)\s*\n\s*[0-9]{4}-[0-9]{2}-[0-9]{2}",
        text,
    )
    if timeline_status:
        return timeline_status

    aftersale_status = first_match(r"售后状态\s*\n\s*([^\n]+)", text)
    if aftersale_status:
        for term in REFUND_STATUS_TERMS:
            if term in aftersale_status:
                return term

    found = []
    for term in REFUND_STATUS_TERMS:
        if term in text and term not in found:
            found.append(term)
    return "，".join(found) if found else None


def extract_label_value(labels: tuple[str, ...], text: str) -> str | None:
    for label in labels:
        patterns = (
            rf"{re.escape(label)}\s*[:：]\s*([^\n\r]+)",
            rf"{re.escape(label)}\s+([^\n\r]+)",
        )
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                value = normalize_text(match.group(1))
                if value:
                    return value
    return None


def extract_from_segment(order_sn: str, segment: str) -> ExtractedOrder:
    order = ExtractedOrder(order_sn=order_sn, raw_text=segment[:4000])
    order.deal_time = first_match(r"成交时间[:：]\s*([0-9]{4}-[0-9]{2}-[0-9]{2}\s+[0-9]{2}:[0-9]{2}(?::[0-9]{2})?)", segment)
    order.goods_id = first_match(r"\bID[:：]\s*([0-9]+)", segment)
    order.status = extract_status(segment)
    order.tracking_no = first_match(r"(?:物流信息[:：][\s\S]{0,80}?)([0-9]{10,})", segment)
    order.express_company = first_match(r"物流信息[:：]\s*([^\s\n：:]+)", segment)
    fill_order_from_lines(order, segment)
    return order


def fill_order_from_lines(order: ExtractedOrder, text: str) -> None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    id_index = None
    for index, line in enumerate(lines):
        if re.search(r"\bID[:：]\s*[0-9]+", line):
            id_index = index
            break

    if id_index is not None:
        if not order.goods_id:
            order.goods_id = first_match(r"\bID[:：]\s*([0-9]+)", lines[id_index])
        for candidate in reversed(lines[:id_index]):
            if candidate in {"预览", "复制", "有备注"}:
                continue
            if candidate.startswith("订单编号") or candidate.startswith("成交时间"):
                continue
            order.goods_name = order.goods_name or candidate
            break
        if id_index + 1 < len(lines):
            next_line = lines[id_index + 1]
            if not any(term in next_line for term in ORDER_STATUS_TERMS):
                order.sku = order.sku or next_line

    status_index = None
    for index, line in enumerate(lines):
        if extract_status(line):
            status_index = index
            order.status = order.status or extract_status(line)
            break

    if status_index is not None:
        nearby = lines[status_index + 1 : status_index + 8]
        if not order.quantity:
            for line in nearby:
                if re.fullmatch(r"[0-9]+", line):
                    order.quantity = line
                    break
        amounts = []
        for line in nearby:
            if re.fullmatch(r"[0-9]+\.[0-9]{2}", line):
                amounts.append(line)
        if amounts:
            order.goods_total = order.goods_total or amounts[0]
        if len(amounts) > 1:
            order.received_amount = order.received_amount or amounts[1]


def extract_orders_from_text(text: str) -> list[ExtractedOrder]:
    orders: list[ExtractedOrder] = []
    for match in re.finditer(r"订单编号[:：]\s*([0-9-]+)", text):
        order_sn = match.group(1)
        segment = text[match.start() : match.start() + 5000]
        orders.append(extract_from_segment(order_sn, segment))
    return merge_orders(orders)


def extract_orders_from_tables(tables: list[dict[str, Any]]) -> list[ExtractedOrder]:
    orders: list[ExtractedOrder] = []
    current: ExtractedOrder | None = None

    for table in tables:
        for row in table.get("rows", []):
            row_text = normalize_text(row.get("text"))
            cells = [
                normalize_text(cell.get("text"))
                for cell in row.get("cells", [])
                if normalize_text(cell.get("text"))
            ]

            order_sn = first_match(r"订单编号[:：]\s*([0-9-]+)", row_text)
            if order_sn:
                if current:
                    orders.append(current)
                current = extract_from_segment(order_sn, row_text)
                current.raw_rows.append(row_text)
                continue

            if not current:
                continue

            if row_text:
                current.raw_rows.append(row_text)

            if "ID:" in row_text or "ID：" in row_text:
                nonempty = cells
                if nonempty:
                    current.goods_name = nonempty[0].split("ID:")[0].split("ID：")[0].strip() or current.goods_name
                    current.goods_id = first_match(r"\bID[:：]\s*([0-9]+)", nonempty[0]) or current.goods_id
                    after_id = re.split(r"\bID[:：]\s*[0-9]+", nonempty[0], maxsplit=1)
                    if len(after_id) > 1:
                        current.sku = after_id[1].strip() or current.sku
                if len(nonempty) > 1:
                    current.status = extract_status(nonempty[1]) or current.status
                if len(nonempty) > 2:
                    current.quantity = nonempty[2]
                if len(nonempty) > 3:
                    current.goods_total = nonempty[3]
                if len(nonempty) > 4:
                    current.received_amount = nonempty[4]
                if len(nonempty) > 6:
                    current.buyer = nonempty[6]

            if "物流信息" in row_text:
                current.express_company = first_match(r"物流信息[:：]\s*([^\s\n：:]+)", row_text) or current.express_company
                current.tracking_no = first_match(r"(?:物流信息[:：][\s\S]{0,80}?)([0-9]{10,})", row_text) or current.tracking_no

    if current:
        orders.append(current)

    return merge_orders(orders)


def merge_orders(orders: list[ExtractedOrder]) -> list[ExtractedOrder]:
    merged: dict[str, ExtractedOrder] = {}
    for order in orders:
        existing = merged.get(order.order_sn)
        if not existing:
            merged[order.order_sn] = order
            continue
        for field_name in (
            "deal_time",
            "status",
            "goods_name",
            "goods_id",
            "sku",
            "quantity",
            "goods_total",
            "received_amount",
            "buyer",
            "express_company",
            "tracking_no",
            "raw_text",
        ):
            if not getattr(existing, field_name) and getattr(order, field_name):
                setattr(existing, field_name, getattr(order, field_name))
        existing.raw_rows.extend(row for row in order.raw_rows if row not in existing.raw_rows)
    return list(merged.values())


def extract_field_pairs(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if "：" in line or ":" in line:
            key, value = re.split(r"[:：]", line, maxsplit=1)
            key = normalize_text(key)
            value = normalize_text(value)
            if key and value and len(key) <= 20:
                fields.setdefault(key, value)
            continue

        if index + 1 >= len(lines):
            continue
        next_line = lines[index + 1].strip()
        if (
            1 <= len(line) <= 20
            and next_line
            and not re.search(r"[。！？!?]", line)
            and line not in fields
        ):
            if any(marker in line for marker in ("订单", "售后", "退款", "原因", "时间", "金额", "状态", "商品")):
                fields.setdefault(line, next_line)
    return fields


def extract_refunds_from_snapshot(snapshot: dict[str, Any]) -> list[ExtractedRefund]:
    url = snapshot.get("url") or ""
    text = snapshot.get("text") or ""
    if "aftersales-ssr/detail" not in url and not ("售后详情" in text and "售后编码" in text):
        return []

    fields = extract_field_pairs(text)
    refund = ExtractedRefund(
        page_url=url,
        aftersales_id=query_value(url, "id")
        or extract_label_value(("售后编码", "售后单号", "退款编号"), text)
        or fields.get("售后编号")
        or fields.get("售后单号")
        or fields.get("退款编号"),
        order_sn=query_value(url, "orderSn")
        or first_match(r"(?:订单编号|订单号|orderSn)\s*[:：]?\s*([0-9-]+)", text),
        aftersales_type=extract_label_value(("售后类型", "退款类型"), text),
        status=extract_refund_status(text) or fields.get("售后状态") or fields.get("退款状态"),
        refund_amount=extract_label_value(("退款金额", "申请退款金额", "实退金额", "售后金额"), text),
        apply_reason=extract_label_value(("申请原因", "退款原因", "售后原因"), text),
        apply_desc=extract_label_value(("售后申请说明", "申请说明", "退款说明"), text),
        apply_time=extract_label_value(("申请时间", "售后申请时间", "退款申请时间"), text),
        success_time=extract_label_value(("退款成功时间", "成功时间", "完成时间"), text)
        or first_match(r"退款成功\s*([0-9]{4}-[0-9]{2}-[0-9]{2}\s+[0-9]{2}:[0-9]{2}:[0-9]{2})", text),
        ship_express_company=extract_label_value(("发货物流公司",), text),
        ship_tracking_no=extract_label_value(("发货快递单号",), text),
        return_express_company=extract_label_value(("退货物流公司", "退货快递公司"), text)
        or first_match(r"退货物流[\s\S]{0,120}?快递公司[:：]\s*([^\n\r]+)", text),
        return_tracking_no=extract_label_value(("退货快递单号",), text)
        or first_match(r"退货物流[\s\S]{0,180}?快递单号[:：]\s*([0-9]+)", text),
        goods_name=extract_label_value(("商品名称", "商品信息"), text),
        goods_id=first_match(r"\bID[:：]\s*([0-9]+)", text) or extract_label_value(("商品ID", "商品 Id"), text),
        raw_text=text[:6000],
        fields=fields,
    )
    return [refund]


def make_output_dir(base_dir: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output_dir = base_dir / f"dom-{stamp}"
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir


def safe_name(index: int, url: str) -> str:
    parts = urlsplit(url)
    path = re.sub(r"[^a-zA-Z0-9_-]+", "-", parts.path.strip("/") or "page").strip("-")
    return f"page-{index:02d}-{path[:80] or 'page'}"


def save_snapshot(output_dir: Path, index: int, snapshot: dict[str, Any], save_html: bool) -> dict[str, Any]:
    name = safe_name(index, snapshot.get("url") or f"page-{index}")
    text_path = output_dir / f"{name}.txt"
    json_path = output_dir / f"{name}.json"
    html_path = output_dir / f"{name}.html"

    text_path.write_text(snapshot.get("text") or "", encoding="utf-8")
    if save_html:
        html_path.write_text(snapshot.get("html") or "", encoding="utf-8")

    orders = merge_orders(
        extract_orders_from_tables(snapshot.get("tables") or [])
        + extract_orders_from_text(snapshot.get("text") or "")
    )
    refunds = extract_refunds_from_snapshot(snapshot)
    snapshot_for_json = dict(snapshot)
    snapshot_for_json.pop("html", None)
    snapshot_for_json["html_file"] = html_path.name if save_html else None
    snapshot_for_json["text_file"] = text_path.name
    snapshot_for_json["extracted_orders"] = [asdict(order) for order in orders]
    snapshot_for_json["extracted_refunds"] = [asdict(refund) for refund in refunds]
    json_path.write_text(json.dumps(snapshot_for_json, ensure_ascii=False, indent=2), encoding="utf-8")
    return snapshot_for_json


def parse_html_file(args: argparse.Namespace) -> int:
    base_dir = args.output_dir or Path("captures") / args.shop
    output_dir = make_output_dir(base_dir)
    markup = args.html_file.read_text(encoding="utf-8")
    text = html_to_text(markup)
    snapshot = {
        "url": str(args.html_file),
        "title": args.html_file.name,
        "capturedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "text": text,
        "html": markup,
        "tables": [],
        "links": [],
        "buttons": [],
        "inputs": [],
    }
    saved = save_snapshot(output_dir, 1, snapshot, not args.no_html)
    combined_path = output_dir / "dom-snapshot.json"
    combined_path.write_text(json.dumps({"pages": [saved]}, ensure_ascii=False, indent=2), encoding="utf-8")
    print_result(output_dir, [saved])
    return 0


def capture_from_chrome(args: argparse.Namespace) -> int:
    if args.launch and not cdp_available(args.port):
        profile_dir = args.profile_dir or Path(".chrome-profiles") / args.shop
        launch_chrome(args.port, profile_dir)

    if not cdp_available(args.port):
        print(f"没有检测到开启 CDP 的 Chrome：127.0.0.1:{args.port}")
        print("请先运行 ./pdd-dom-live shop01，或 ./pdd-listen shop01 --launch，让 Chrome 带监听端口启动。")
        return 1

    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError:
        print("缺少 playwright，请先执行 .venv/bin/pip install -r requirements.txt")
        return 1

    base_dir = args.output_dir or Path("captures") / args.shop
    output_dir = make_output_dir(base_dir)
    pages: list[dict[str, Any]] = []

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        seen_urls = []
        contexts = browser.contexts
        if not contexts:
            print("已连接 Chrome，但没有找到可用浏览器上下文。")
            return 1

        if args.url:
            context = contexts[0]
            for target_url in args.url:
                page = context.new_page()
                print(f"打开页面: {target_url}")
                page.goto(target_url, wait_until="domcontentloaded")
                if args.wait > 0:
                    time.sleep(args.wait)

        if args.interactive:
            print()
            if args.open_refund:
                print("请在打开的 Chrome 中先搜索订单号，确保结果里能看到“退款成功”。")
                print("然后回到这个终端按回车；脚本会自动点击“退款成功”并保存详情页 DOM。")
            else:
                print("请在打开的 Chrome 中完成操作：搜索订单号，点击退款成功，进入退款详情页。")
                print("到退款详情页后，回到这个终端按回车保存 DOM。")
            try:
                input()
            except EOFError:
                pass

        if args.open_refund:
            detail_page = open_refund_detail_page(contexts)
            if detail_page and args.wait > 0:
                time.sleep(args.wait)

        index = 0
        for context in browser.contexts:
            for page in context.pages:
                page_url = page.url or ""
                seen_urls.append(page_url)
                if args.list_pages:
                    continue
                if args.match and args.match not in page_url:
                    continue
                if page.is_closed():
                    continue
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=1500)
                except Exception:
                    pass
                try:
                    snapshot = page.evaluate(SNAPSHOT_JS)
                except Exception as exc:
                    print(f"DOM 读取失败: {page_url} ({exc})")
                    continue
                index += 1
                pages.append(save_snapshot(output_dir, index, snapshot, not args.no_html))

    if args.list_pages:
        print("当前 CDP Chrome 标签页:")
        for url in seen_urls:
            print(f"- {url or '(blank)'}")
        return 0

    combined_path = output_dir / "dom-snapshot.json"
    combined_path.write_text(json.dumps({"pages": pages}, ensure_ascii=False, indent=2), encoding="utf-8")
    if not pages:
        print("没有匹配到可保存的页面。当前 CDP Chrome 标签页:")
        for url in seen_urls:
            print(f"- {url or '(blank)'}")
        print(f"当前过滤条件: --match {args.match!r}")
    print_result(output_dir, pages)
    return 0


def open_refund_detail_page(contexts: list[Any]) -> Any | None:
    pages = [page for context in contexts for page in context.pages if not page.is_closed()]
    source_pages = [
        page for page in pages
        if "mms.pinduoduo.com/orders/list" in (page.url or "")
    ] or [
        page for page in pages
        if "mms.pinduoduo.com" in (page.url or "")
    ]

    for page in reversed(source_pages):
        try:
            before_pages = {
                id(existing_page): existing_page
                for context in contexts
                for existing_page in context.pages
            }
            result = page.evaluate(OPEN_REFUND_JS)
            print(f"点击退款入口: {result}")
            if not result.get("clicked"):
                continue

            for _ in range(30):
                current_pages = [p for context in contexts for p in context.pages if not p.is_closed()]
                for current_page in current_pages:
                    current_url = current_page.url or ""
                    if "aftersales-ssr/detail" in current_url:
                        print(f"已进入退款详情页: {current_url}")
                        try:
                            current_page.wait_for_load_state("domcontentloaded", timeout=3000)
                        except Exception:
                            pass
                        return current_page
                time.sleep(0.5)

            for context in contexts:
                for current_page in context.pages:
                    if id(current_page) not in before_pages:
                        print(f"发现新标签页: {current_page.url}")
                        return current_page
        except Exception as exc:
            print(f"自动点击退款入口失败: {exc}")
    return None


def print_result(output_dir: Path, pages: list[dict[str, Any]]) -> None:
    order_count = sum(len(page.get("extracted_orders") or []) for page in pages)
    refund_count = sum(len(page.get("extracted_refunds") or []) for page in pages)
    print(f"DOM 输出目录: {output_dir}")
    print(f"页面数量: {len(pages)}")
    print(f"提取订单数: {order_count}")
    print(f"提取退款详情数: {refund_count}")
    for page in pages:
        print(f"- {page.get('url')}")
        for order in page.get("extracted_orders") or []:
            print(
                "  "
                f"订单 {order.get('order_sn')} | "
                f"状态 {order.get('status') or '-'} | "
                f"金额 {order.get('received_amount') or order.get('goods_total') or '-'}"
            )
        for refund in page.get("extracted_refunds") or []:
            print(
                "  "
                f"退款详情 orderSn={refund.get('order_sn') or '-'} | "
                f"售后ID={refund.get('aftersales_id') or '-'} | "
                f"状态={refund.get('status') or '-'} | "
                f"金额={refund.get('refund_amount') or '-'}"
            )


def main() -> int:
    args = parse_args()
    if args.html_file:
        return parse_html_file(args)
    return capture_from_chrome(args)


if __name__ == "__main__":
    raise SystemExit(main())
