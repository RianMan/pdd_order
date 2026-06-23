#!/usr/bin/env python3
"""Query PDD refund details from order numbers and export a new workbook."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
import xml.etree.ElementTree as ET

from pdd_dom_snapshot import (
    DEFAULT_DEBUG_PORT,
    DEFAULT_URL,
    SNAPSHOT_JS,
    cdp_available,
    extract_refunds_from_snapshot,
    launch_chrome,
)


DEFAULT_INPUT = Path.home() / "Downloads" / "待处理售后1.xlsx"
RESULT_COLUMNS = [
    "查询状态",
    "查询备注",
    "售后ID",
    "售后类型",
    "退款状态",
    "退款金额",
    "申请原因",
    "售后申请说明",
    "申请时间",
    "退款成功时间",
    "发货物流公司",
    "发货快递单号",
    "退货快递公司",
    "退货快递单号",
    "快递公司",
    "快递单号",
    "详情页URL",
]

SEARCH_ORDER_JS = r"""
(orderSn) => {
  const textOf = (element) => (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim();
  const isVisible = (element) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const setValue = (input, value) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    if (setter) {
      setter.call(input, value);
    } else {
      input.value = value;
    }
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const nearestButton = (input, labels) => {
    const inputRect = input.getBoundingClientRect();
    const inputCenterX = inputRect.left + inputRect.width / 2;
    const inputCenterY = inputRect.top + inputRect.height / 2;
    return Array.from(document.querySelectorAll('button,a,[role="button"]'))
      .filter(isVisible)
      .map((element) => {
        const rect = element.getBoundingClientRect();
        const centerX = rect.left + rect.width / 2;
        const centerY = rect.top + rect.height / 2;
        return {
          element,
          text: textOf(element),
          distance: Math.abs(centerX - inputCenterX) + Math.abs(centerY - inputCenterY)
        };
      })
      .filter((item) => labels.some((label) => item.text === label || item.text.includes(label)))
      .sort((a, b) => a.distance - b.distance)[0];
  };

  const inputs = Array.from(document.querySelectorAll('input'));
  const input = inputs.find((item) => (item.placeholder || '').includes('完整订单编号'))
    || inputs.find((item) => (item.placeholder || '').includes('订单编号'))
    || inputs.find((item) => (item.name || '').toLowerCase().includes('ordersn'));

  if (!input) {
    return {
      ok: false,
      reason: '未找到订单编号输入框',
      placeholders: inputs.map((item) => item.placeholder || item.name || '').filter(Boolean).slice(0, 20)
    };
  }

  input.scrollIntoView({ block: 'center', inline: 'center' });
  input.focus();
  setValue(input, '');
  setValue(input, orderSn);

  const queryButton = nearestButton(input, ['查询']);

  if (!queryButton) {
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
    input.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', bubbles: true }));
    return { ok: true, clicked: 'Enter', value: input.value };
  }

  queryButton.element.click();
  return { ok: true, clicked: queryButton.text, value: input.value, distance: queryButton.distance };
}
"""

SEARCH_AFTERSALE_JS = r"""
(orderSn) => {
  const textOf = (element) => (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim();
  const isVisible = (element) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const setValue = (input, value) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    if (setter) {
      setter.call(input, value);
    } else {
      input.value = value;
    }
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const nearestButton = (input, labels) => {
    const inputRect = input.getBoundingClientRect();
    const inputCenterX = inputRect.left + inputRect.width / 2;
    const inputCenterY = inputRect.top + inputRect.height / 2;
    return Array.from(document.querySelectorAll('button,a,[role="button"]'))
      .filter(isVisible)
      .map((element) => {
        const rect = element.getBoundingClientRect();
        const centerX = rect.left + rect.width / 2;
        const centerY = rect.top + rect.height / 2;
        return {
          element,
          text: textOf(element),
          distance: Math.abs(centerX - inputCenterX) + Math.abs(centerY - inputCenterY)
        };
      })
      .filter((item) => labels.some((label) => item.text === label || item.text.includes(label)))
      .sort((a, b) => a.distance - b.distance)[0];
  };

  const inputs = Array.from(document.querySelectorAll('input'));
  const input = inputs.find((item) => (item.placeholder || '').includes('订单编号/物流单号'))
    || inputs.find((item) => (item.placeholder || '').includes('售后编号'))
    || inputs.find((item) => (item.placeholder || '').includes('订单编号'));

  if (!input) {
    return {
      ok: false,
      reason: '未找到售后搜索输入框',
      placeholders: inputs.map((item) => item.placeholder || item.name || '').filter(Boolean).slice(0, 20)
    };
  }

  input.scrollIntoView({ block: 'center', inline: 'center' });
  input.focus();
  setValue(input, '');
  setValue(input, orderSn);

  const searchButton = nearestButton(input, ['搜索', '查询']);

  if (!searchButton) {
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
    input.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', bubbles: true }));
    return { ok: true, clicked: 'Enter', value: input.value };
  }

  searchButton.element.click();
  return { ok: true, clicked: searchButton.text, value: input.value, distance: searchButton.distance };
}
"""

CLICK_AFTERSALE_JS = r"""
(orderSn) => {
  const textOf = (element) => (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim();
  const isVisible = (element) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const orderTextNode = Array.from(document.querySelectorAll('body *'))
    .filter((element) => isVisible(element) && textOf(element).includes(orderSn))
    .sort((a, b) => textOf(a).length - textOf(b).length)[0];
  const root = orderTextNode
    ? (orderTextNode.closest('tbody') || orderTextNode.closest('table') || orderTextNode.closest('form') || document)
    : document;

  const terms = ['退款成功', '退款中', '售后中', '售后关闭', '已拒绝', '已撤销'];
  const candidates = Array.from(root.querySelectorAll('a,button,[role="button"],span'))
    .filter(isVisible)
    .map((element) => ({ element, text: textOf(element) }))
    .filter((item) => terms.some((term) => item.text === term || item.text.includes(term)));

  const direct = candidates.find((item) => ['A', 'BUTTON'].includes(item.element.tagName) || item.element.getAttribute('role') === 'button')
    || candidates.find((item) => item.element.closest('a,button,[role="button"]'))
    || candidates[0];

  if (!direct) {
    return { clicked: false, reason: '没有找到退款/售后入口' };
  }

  const clickable = direct.element.closest('a,button,[role="button"]') || direct.element;
  const href = clickable.href || clickable.closest('a')?.href || '';
  clickable.scrollIntoView({ block: 'center', inline: 'center' });
  clickable.click();
  return { clicked: true, text: direct.text, tag: clickable.tagName, href };
}
"""

ORDER_SEARCH_STATE_JS = r"""
(orderSn) => {
  const norm = (value) => (value || '').replace(/\s+/g, ' ').trim();
  const bodyText = norm(document.body ? document.body.innerText : '');
  const resultText = Array.from(document.querySelectorAll(
    'table,tbody,tr,[data-testid*="table"],[class*="TB_body"],[class*="TB_table"]'
  )).map((element) => norm(element.innerText || element.textContent || '')).join('\n');

  return {
    found: resultText.includes(orderSn),
    empty: /共查询到\s*0\s*个订单/.test(bodyText) || bodyText.includes('暂无数据'),
    frequent: bodyText.includes('操作频繁'),
    bodyHasOrder: bodyText.includes(orderSn),
    resultText: resultText.slice(0, 500)
  };
}
"""

CLICK_AFTERSALE_DETAIL_JS = r"""
(orderSn) => {
  const textOf = (element) => (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim();
  const isVisible = (element) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const orderNode = Array.from(document.querySelectorAll('body *'))
    .find((element) => isVisible(element) && textOf(element).includes(orderSn));
  const root = orderNode
    ? (orderNode.closest('tbody') || orderNode.closest('tr') || orderNode.closest('table') || orderNode.closest('form') || document)
    : document;

  const wanted = ['查看详情', '处理', '去处理', '售后详情', '退款成功', '退款中'];
  const candidates = Array.from(root.querySelectorAll('a,button,[role="button"],span'))
    .filter(isVisible)
    .map((element) => ({ element, text: textOf(element), href: element.href || '' }))
    .filter((item) => wanted.some((term) => item.text === term || item.text.includes(term)) || item.href.includes('aftersale'));

  const direct = candidates.find((item) => ['查看详情', '处理', '去处理'].includes(item.text))
    || candidates.find((item) => ['A', 'BUTTON'].includes(item.element.tagName) || item.element.getAttribute('role') === 'button')
    || candidates.find((item) => item.element.closest('a,button,[role="button"]'))
    || candidates[0];

  if (!direct) {
    return { clicked: false, reason: '售后列表没有找到详情入口' };
  }

  const clickable = direct.element.closest('a,button,[role="button"]') || direct.element;
  clickable.scrollIntoView({ block: 'center', inline: 'center' });
  clickable.click();
  return { clicked: true, text: direct.text, tag: clickable.tagName, href: direct.href };
}
"""


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export PDD refund details by order number.")
    parser.add_argument("shop", nargs="?", default="shop01", help="店铺标识，默认 shop01")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help=f"输入 xlsx，默认 {DEFAULT_INPUT}")
    parser.add_argument("--sheet", help="要读取的 sheet 名，默认第一个 sheet")
    parser.add_argument("--order-column", default="订单编号", help="订单号列名，默认 订单编号")
    parser.add_argument(
        "--only-status",
        action="append",
        default=[],
        help="只跑输入表中 查询状态 等于该值的行，可重复传入。用于重跑失败行。",
    )
    parser.add_argument("--order-sn", action="append", default=[], help="只查询指定订单号，可重复传入")
    parser.add_argument("--limit", type=int, help="最多查询多少条，用于试跑")
    parser.add_argument("--output-dir", type=Path, help="输出目录，默认 outputs/<shop>")
    parser.add_argument("--output", type=Path, help="输出 xlsx 路径，默认自动生成")
    parser.add_argument("--port", type=int, default=DEFAULT_DEBUG_PORT, help="CDP 端口，默认 9222")
    parser.add_argument("--launch", action="store_true", help="如果没有 CDP Chrome，则启动一个专用 Chrome")
    parser.add_argument("--profile-dir", type=Path, help="Chrome 用户目录，默认 .chrome-profiles/<shop>")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"订单查询页，默认 {DEFAULT_URL}")
    parser.add_argument(
        "--aftersale-url",
        default="https://mms.pinduoduo.com/aftersales/aftersale_list",
        help="售后工作台地址，仅配合 --fallback-aftersale 使用",
    )
    parser.add_argument(
        "--fallback-aftersale",
        action="store_true",
        help="订单页查不到时，再去售后工作台尝试搜索。默认关闭。",
    )
    parser.add_argument("--search-timeout", type=float, default=20.0, help="单个订单搜索等待秒数，默认 20")
    parser.add_argument("--post-search-wait", type=float, default=2.5, help="点击查询后先等待秒数，避免读到上一轮旧结果，默认 2.5")
    parser.add_argument("--detail-timeout", type=float, default=60.0, help="详情页等待秒数，默认 60")
    parser.add_argument("--delay", type=float, default=3.0, help="每单结束后的等待秒数，默认 3")
    parser.add_argument("--keep-detail-pages", action="store_true", help="查询后不关闭退款详情页")
    parser.add_argument("--no-dom", action="store_true", help="不保存每单详情 DOM 调试文件")
    parser.add_argument("--dry-run", action="store_true", help="只读取 Excel 和打印将查询的订单，不连接 Chrome")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    input_path = args.input.expanduser()
    if not input_path.exists():
        print(f"输入文件不存在: {input_path}")
        return 1

    sheet_name, rows = read_xlsx(input_path, args.sheet)
    header_index = find_header_index(rows, args.order_column)
    if header_index is None:
        print(f"没有找到列名: {args.order_column}")
        return 1

    headers = rows[header_index]
    order_col = headers.index(args.order_column)
    data_rows = rows[header_index + 1 :]
    targets = select_target_rows(
        headers,
        data_rows,
        order_col,
        args.order_sn,
        args.limit,
        args.only_status,
    )

    print(f"输入文件: {input_path}")
    print(f"Sheet: {sheet_name}")
    print(f"待查询订单数: {len(targets)}")
    if args.dry_run:
        for _, row in targets[:20]:
            print(f"- {cell(row, order_col)}")
        return 0

    if not targets:
        print("没有可查询的订单。")
        return 0

    output_dir = args.output_dir or Path("outputs") / args.shop
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output_xlsx = args.output or output_dir / f"refund-details-{stamp}.xlsx"
    output_csv = output_xlsx.with_suffix(".csv")
    dom_dir = output_dir / f"refund-dom-{stamp}"
    if not args.no_dom:
        dom_dir.mkdir(parents=True, exist_ok=True)

    output_result_columns = [column for column in RESULT_COLUMNS if column not in headers]
    results: list[list[str]] = []
    result_by_source_index: dict[int, list[str]] = {}
    if args.launch and not cdp_available(args.port):
        profile_dir = args.profile_dir or Path(".chrome-profiles") / args.shop
        launch_chrome(args.port, profile_dir)

    if not cdp_available(args.port):
        print(f"没有检测到开启 CDP 的 Chrome：127.0.0.1:{args.port}")
        print(f"请先运行：./pdd-refund-export {args.shop} --launch --order-sn <订单编号>")
        return 1

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError:
        print("缺少 playwright，请先执行 .venv/bin/pip install -r requirements.txt")
        return 1

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        try:
            context = browser.contexts[0] if browser.contexts else browser.new_context()

            for index, (source_index, row) in enumerate(targets, 1):
                order_sn = cell(row, order_col)
                print(f"[{index}/{len(targets)}] 查询订单 {order_sn}")
                try:
                    page = get_order_page(context, args.url)
                    result = query_one_order(context, page, order_sn, args, dom_dir)
                except PlaywrightError as exc:
                    result = empty_result("查询失败", str(exc))
                except Exception as exc:
                    result = empty_result("查询失败", str(exc))
                output_row = apply_result_to_row(row, headers, output_result_columns, result)
                results.append(output_row)
                result_by_source_index[source_index] = output_row
                print(f"  {result.get('查询状态')}: {result.get('查询备注') or result.get('售后类型') or '-'}")
                if args.delay > 0 and index < len(targets):
                    time.sleep(args.delay)
        finally:
            try:
                browser.close()
            except Exception:
                pass

    output_headers = headers + output_result_columns
    if args.only_status and not args.order_sn:
        results = []
        for source_index, row in enumerate(data_rows, 1):
            if not cell(row, order_col):
                continue
            results.append(
                result_by_source_index.get(
                    source_index,
                    pad_existing_row(row, headers, output_result_columns),
                )
            )
    write_csv(output_csv, output_headers, results)
    write_xlsx(output_xlsx, "售后查询结果", [output_headers] + results)

    print(f"已输出 XLSX: {output_xlsx}")
    print(f"已输出 CSV: {output_csv}")
    if not args.no_dom:
        print(f"DOM 调试目录: {dom_dir}")
    return 0


def query_one_order(context: Any, page: Any, order_sn: str, args: argparse.Namespace, dom_dir: Path) -> dict[str, str]:
    if not order_sn:
        return empty_result("跳过", "订单号为空")

    close_stale_detail_pages(context, order_sn)
    if "mms.pinduoduo.com/orders/list" not in (page.url or ""):
        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
    else:
        page.bring_to_front()

    search_result = page.evaluate(SEARCH_ORDER_JS, order_sn)
    if not search_result.get("ok"):
        note = f"订单页搜索失败: {search_result.get('reason') or '搜索框不可用'}"
        if args.fallback_aftersale:
            return query_after_sale_list(context, order_sn, args, dom_dir, note)
        return empty_result("查询失败", note)

    if args.post_search_wait > 0:
        time.sleep(args.post_search_wait)
    state = wait_for_order_search_state(page, order_sn, args.search_timeout)
    if state.get("frequent"):
        return empty_result("查询失败", "页面提示操作频繁")
    if not state.get("found"):
        note = "订单列表没有出现该订单号"
        if state.get("empty"):
            note = "订单页返回 0 条"
        if args.fallback_aftersale:
            return query_after_sale_list(context, order_sn, args, dom_dir, note)
        return empty_result("未找到", note)

    before_pages = page_id_set(context)
    click_result = page.evaluate(CLICK_AFTERSALE_JS, order_sn)
    if not click_result.get("clicked"):
        note = click_result.get("reason") or "没有可点击的退款/售后入口"
        if args.fallback_aftersale:
            return query_after_sale_list(context, order_sn, args, dom_dir, note)
        return empty_result("无售后入口", note)

    detail_page = wait_for_detail_page(context, order_sn, args.detail_timeout, before_pages)
    if detail_page is None and click_result.get("href"):
        detail_page = open_detail_href(context, str(click_result.get("href")), order_sn, args.detail_timeout)
    if detail_page is None:
        return empty_result("查询失败", "点击售后入口后没有进入详情页")

    try:
        detail_page.wait_for_load_state("domcontentloaded", timeout=8000)
    except Exception:
        pass
    try:
        detail_page.wait_for_function(
            "() => document.body && (document.body.innerText.includes('售后详情') || document.body.innerText.includes('售后编码'))",
            timeout=int(args.detail_timeout * 1000),
        )
    except Exception:
        pass

    snapshot = detail_page.evaluate(SNAPSHOT_JS)
    if not args.no_dom:
        save_order_snapshot(dom_dir, order_sn, snapshot)

    refunds = extract_refunds_from_snapshot(snapshot)
    if not args.keep_detail_pages and detail_page is not page:
        try:
            detail_page.close()
        except Exception:
            pass

    if not refunds:
        return empty_result("未提取到详情", "详情页打开了，但没有识别出售后字段")

    refund = asdict(refunds[0])
    return refund_to_result(refund)


def query_after_sale_list(
    context: Any,
    order_sn: str,
    args: argparse.Namespace,
    dom_dir: Path,
    previous_note: str,
) -> dict[str, str]:
    page = get_or_open_page(context, "mms.pinduoduo.com/aftersales/aftersale_list", args.aftersale_url)
    search_result = page.evaluate(SEARCH_AFTERSALE_JS, order_sn)
    if not search_result.get("ok"):
        return empty_result("查询失败", f"{previous_note}; 售后页搜索失败: {search_result.get('reason') or '搜索框不可用'}")

    try:
        page.wait_for_function(
            "(orderSn) => document.body && document.body.innerText.includes(orderSn)",
            arg=order_sn,
            timeout=int(args.search_timeout * 1000),
        )
    except Exception:
        body_text = safe_body_text(page)
        if "操作频繁" in body_text:
            return empty_result("查询失败", "售后页提示操作频繁")
        return empty_result("未找到", f"{previous_note}; 售后工作台也没有出现该订单号")

    click_result = page.evaluate(CLICK_AFTERSALE_DETAIL_JS, order_sn)
    if not click_result.get("clicked"):
        return empty_result("无售后入口", f"{previous_note}; {click_result.get('reason') or '售后列表无详情入口'}")

    detail_page = wait_for_detail_page(context, order_sn, args.detail_timeout)
    if detail_page is None:
        return empty_result("查询失败", "售后列表点击详情后没有进入详情页")

    try:
        detail_page.wait_for_load_state("domcontentloaded", timeout=8000)
    except Exception:
        pass
    try:
        detail_page.wait_for_function(
            "() => document.body && (document.body.innerText.includes('售后详情') || document.body.innerText.includes('售后编码'))",
            timeout=int(args.detail_timeout * 1000),
        )
    except Exception:
        pass

    snapshot = detail_page.evaluate(SNAPSHOT_JS)
    if not args.no_dom:
        save_order_snapshot(dom_dir, order_sn, snapshot)

    refunds = extract_refunds_from_snapshot(snapshot)
    if not args.keep_detail_pages and detail_page is not page:
        try:
            detail_page.close()
        except Exception:
            pass

    if not refunds:
        return empty_result("未提取到详情", "售后详情页打开了，但没有识别出售后字段")

    return refund_to_result(asdict(refunds[0]))


def wait_for_order_search_state(page: Any, order_sn: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            state = page.evaluate(ORDER_SEARCH_STATE_JS, order_sn)
            if isinstance(state, dict):
                last_state = state
                if state.get("found") or state.get("empty") or state.get("frequent"):
                    return state
        except Exception as exc:
            last_state = {"error": str(exc)}
        time.sleep(0.5)
    return last_state


def get_order_page(context: Any, url: str) -> Any:
    for page in context.pages:
        if page.is_closed():
            continue
        if "mms.pinduoduo.com/orders/list" in (page.url or ""):
            page.bring_to_front()
            return page
    page = context.new_page()
    print(f"打开订单页: {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    return page


def get_or_open_page(context: Any, url_part: str, url: str) -> Any:
    for page in context.pages:
        if page.is_closed():
            continue
        if url_part in (page.url or ""):
            page.bring_to_front()
            return page
    page = context.new_page()
    print(f"打开页面: {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    return page


def open_detail_href(context: Any, href: str, order_sn: str, timeout: float) -> Any | None:
    if not href or "aftersale" not in href.lower():
        return None
    page = context.new_page()
    try:
        page.goto(href, wait_until="domcontentloaded", timeout=int(timeout * 1000))
    except Exception:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            current_url = page.url or ""
            if "aftersale" in current_url.lower() and order_sn in current_url:
                return page
        except Exception:
            return None
        time.sleep(0.4)
    return page


def wait_for_detail_page(
    context: Any,
    order_sn: str,
    timeout: float,
    before_pages: set[int] | None = None,
) -> Any | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pages = []
        for page in context.pages:
            if before_pages is not None and id(page) not in before_pages:
                pages.append(page)
        for page in context.pages:
            if page not in pages:
                pages.append(page)

        for page in pages:
            try:
                if page.is_closed():
                    continue
                current_url = page.url or ""
            except Exception:
                continue
            if "aftersale" in current_url.lower() and order_sn in current_url:
                return page
        time.sleep(0.4)
    return None


def page_id_set(context: Any) -> set[int]:
    return {id(page) for page in context.pages}


def close_stale_detail_pages(context: Any, order_sn: str) -> None:
    for page in list(context.pages):
        try:
            if page.is_closed():
                continue
            page_url = page.url or ""
            if "aftersales-ssr/detail" not in page_url:
                continue
            if order_sn and order_sn in page_url:
                continue
            page.close()
        except Exception:
            pass


def refund_to_result(refund: dict[str, Any]) -> dict[str, str]:
    return {
        "查询状态": "成功",
        "查询备注": "",
        "售后ID": refund.get("aftersales_id") or "",
        "售后类型": refund.get("aftersales_type") or "",
        "退款状态": refund.get("status") or "",
        "退款金额": refund.get("refund_amount") or "",
        "申请原因": refund.get("apply_reason") or "",
        "售后申请说明": refund.get("apply_desc") or "",
        "申请时间": refund.get("apply_time") or "",
        "退款成功时间": refund.get("success_time") or "",
        "发货物流公司": refund.get("ship_express_company") or "",
        "发货快递单号": refund.get("ship_tracking_no") or "",
        "退货快递公司": refund.get("return_express_company") or "",
        "退货快递单号": refund.get("return_tracking_no") or "",
        "快递公司": refund.get("return_express_company") or "",
        "快递单号": refund.get("return_tracking_no") or "",
        "详情页URL": refund.get("page_url") or "",
    }


def empty_result(status: str, note: str) -> dict[str, str]:
    row = {column: "" for column in RESULT_COLUMNS}
    row["查询状态"] = status
    row["查询备注"] = note
    return row


def apply_result_to_row(
    row: list[str],
    headers: list[str],
    extra_columns: list[str],
    result: dict[str, str],
) -> list[str]:
    output = normalize_row(row, len(headers))
    for column, value in result.items():
        if column in headers:
            output[headers.index(column)] = value
    output.extend(result.get(column, "") for column in extra_columns)
    return output


def pad_existing_row(row: list[str], headers: list[str], extra_columns: list[str]) -> list[str]:
    output = normalize_row(row, len(headers))
    output.extend("" for _ in extra_columns)
    return output


def safe_body_text(page: Any) -> str:
    try:
        return page.locator("body").inner_text(timeout=1000)
    except Exception:
        return ""


def save_order_snapshot(dom_dir: Path, order_sn: str, snapshot: dict[str, Any]) -> None:
    safe_order = re.sub(r"[^0-9A-Za-z_-]+", "-", order_sn)
    snapshot_for_json = dict(snapshot)
    html_text = snapshot_for_json.pop("html", "")
    snapshot_for_json["extracted_refunds"] = [
        asdict(item) for item in extract_refunds_from_snapshot(snapshot)
    ]
    (dom_dir / f"{safe_order}.json").write_text(
        json.dumps(snapshot_for_json, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (dom_dir / f"{safe_order}.txt").write_text(snapshot.get("text") or "", encoding="utf-8")
    (dom_dir / f"{safe_order}.html").write_text(html_text or "", encoding="utf-8")


def select_target_rows(
    headers: list[str],
    rows: list[list[str]],
    order_col: int,
    order_sns: list[str],
    limit: int | None,
    only_statuses: list[str] | None = None,
) -> list[tuple[int, list[str]]]:
    wanted = {item.strip() for item in order_sns if item.strip()}
    status_col = headers.index("查询状态") if "查询状态" in headers else None
    wanted_statuses = {item.strip() for item in (only_statuses or []) if item.strip()}
    targets: list[tuple[int, list[str]]] = []
    if wanted:
        seen = set()
        for index, row in enumerate(rows, 1):
            order_sn = cell(row, order_col)
            if order_sn in wanted and order_sn not in seen:
                targets.append((index, row))
                seen.add(order_sn)
        for order_sn in wanted - seen:
            new_row = [""] * len(headers)
            new_row[order_col] = order_sn
            targets.append((0, new_row))
    else:
        for index, row in enumerate(rows, 1):
            if wanted_statuses:
                if status_col is None or cell(row, status_col) not in wanted_statuses:
                    continue
            if cell(row, order_col):
                targets.append((index, row))

    if limit is not None:
        targets = targets[:limit]
    return targets


def read_xlsx(path: Path, sheet_name: str | None = None) -> tuple[str, list[list[str]]]:
    ns = {
        "a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    }
    rel_ns = {"rel": "http://schemas.openxmlformats.org/package/2006/relationships"}

    with ZipFile(path) as workbook:
        shared_strings = read_shared_strings(workbook, ns)
        workbook_root = ET.fromstring(workbook.read("xl/workbook.xml"))
        rels_root = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
        rid_to_target = {
            rel.attrib["Id"]: rel.attrib["Target"]
            for rel in rels_root.findall("rel:Relationship", rel_ns)
        }
        selected_name = None
        selected_target = None
        for sheet in workbook_root.findall("a:sheets/a:sheet", ns):
            current_name = sheet.attrib.get("name") or "Sheet1"
            if sheet_name and current_name != sheet_name:
                continue
            rid = sheet.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            selected_name = current_name
            selected_target = rid_to_target[rid]
            break
        if selected_target is None:
            raise SystemExit(f"没有找到 sheet: {sheet_name}")

        sheet_path = workbook_part_path(selected_target)
        sheet_root = ET.fromstring(workbook.read(sheet_path))
        rows: list[list[str]] = []
        for row in sheet_root.findall("a:sheetData/a:row", ns):
            values: dict[int, str] = {}
            max_index = -1
            for cell_node in row.findall("a:c", ns):
                index = col_to_index(cell_node.attrib.get("r", "A1"))
                values[index] = read_cell_value(cell_node, shared_strings, ns)
                max_index = max(max_index, index)
            rows.append([values.get(i, "") for i in range(max_index + 1)])
        return selected_name or "Sheet1", rows


def read_shared_strings(workbook: ZipFile, ns: dict[str, str]) -> list[str]:
    if "xl/sharedStrings.xml" not in workbook.namelist():
        return []
    root = ET.fromstring(workbook.read("xl/sharedStrings.xml"))
    strings = []
    for item in root.findall("a:si", ns):
        strings.append("".join(node.text or "" for node in item.findall(".//a:t", ns)))
    return strings


def workbook_part_path(target: str) -> str:
    target = target.lstrip("/")
    if target.startswith("xl/"):
        return target
    return "xl/" + target


def read_cell_value(cell_node: ET.Element, shared_strings: list[str], ns: dict[str, str]) -> str:
    cell_type = cell_node.attrib.get("t")
    if cell_type == "inlineStr":
        return "".join(node.text or "" for node in cell_node.findall(".//a:t", ns))
    value_node = cell_node.find("a:v", ns)
    if value_node is None or value_node.text is None:
        formula_node = cell_node.find("a:f", ns)
        return f"={formula_node.text}" if formula_node is not None and formula_node.text else ""
    raw = value_node.text
    if cell_type == "s":
        try:
            return shared_strings[int(raw)]
        except (IndexError, ValueError):
            return raw
    return raw


def write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(headers)
        writer.writerows(rows)


def write_xlsx(path: Path, sheet_name: str, rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sheet_xml = build_sheet_xml(rows)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with ZipFile(path, "w", ZIP_DEFLATED) as workbook:
        workbook.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        workbook.writestr("_rels/.rels", ROOT_RELS_XML)
        workbook.writestr("docProps/app.xml", APP_XML)
        workbook.writestr("docProps/core.xml", CORE_XML.format(created=now))
        workbook.writestr("xl/workbook.xml", WORKBOOK_XML.format(sheet_name=escape(sheet_name[:31])))
        workbook.writestr("xl/_rels/workbook.xml.rels", WORKBOOK_RELS_XML)
        workbook.writestr("xl/styles.xml", STYLES_XML)
        workbook.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def build_sheet_xml(rows: list[list[str]]) -> str:
    max_cols = max((len(row) for row in rows), default=0)
    col_xml = "".join(
        f'<col min="{index}" max="{index}" width="18" customWidth="1"/>'
        for index in range(1, max_cols + 1)
    )
    row_xml = []
    for row_number, row in enumerate(rows, 1):
        cells = []
        for index, value in enumerate(row, 1):
            ref = f"{index_to_col(index - 1)}{row_number}"
            text = escape(str(value or ""))
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>')
        row_xml.append(f'<row r="{row_number}">{"".join(cells)}</row>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<cols>{col_xml}</cols>"
        f'<sheetData>{"".join(row_xml)}</sheetData>'
        "</worksheet>"
    )


def find_header_index(rows: list[list[str]], order_column: str) -> int | None:
    for index, row in enumerate(rows):
        if order_column in row:
            return index
    return None


def normalize_row(row: list[str], width: int) -> list[str]:
    return [cell(row, index) for index in range(width)]


def cell(row: list[str], index: int) -> str:
    return str(row[index]).strip() if index < len(row) and row[index] is not None else ""


def col_to_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()) or "A"
    value = 0
    for letter in letters.upper():
        value = value * 26 + ord(letter) - 64
    return value - 1


def index_to_col(index: int) -> str:
    value = index + 1
    letters = ""
    while value:
        value, remainder = divmod(value - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>"""

WORKBOOK_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="{sheet_name}" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"""

WORKBOOK_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
  <fills count="1"><fill><patternFill patternType="none"/></fill></fills>
  <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""

APP_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>pdd-shop</Application>
</Properties>"""

CORE_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:creator>pdd-shop</dc:creator>
  <cp:lastModifiedBy>pdd-shop</cp:lastModifiedBy>
  <dcterms:created xsi:type="dcterms:W3CDTF">{created}</dcterms:created>
  <dcterms:modified xsi:type="dcterms:W3CDTF">{created}</dcterms:modified>
</cp:coreProperties>"""


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
