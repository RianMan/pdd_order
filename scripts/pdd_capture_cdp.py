#!/usr/bin/env python3
"""Capture PDD merchant requests from a manually operated Chrome via CDP.

This mode is intentionally passive: it can launch a regular Chrome window with
remote debugging enabled, then listens to network traffic while the user
manually browses. It does not click, type, query, or navigate inside pages.
"""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from pdd_capture import ApiCapture, DEFAULT_MATCHES, looks_like_text_response


DEFAULT_DEBUG_PORT = 9222
DEFAULT_URL = "https://mms.pinduoduo.com/"
MAC_CHROME_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
)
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


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Passively capture PDD API calls from Chrome DevTools Protocol."
    )
    parser.add_argument("--shop", required=True, help="店铺标识，例如 shop01")
    parser.add_argument("--port", type=int, default=DEFAULT_DEBUG_PORT, help="CDP 端口，默认 9222")
    parser.add_argument(
        "--launch",
        action="store_true",
        help="启动一个带远程调试端口的普通 Chrome 窗口。默认只连接已打开的 Chrome。",
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"配合 --launch 使用，Chrome 启动时打开的地址。默认 {DEFAULT_URL}。",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        help="配合 --launch 使用的 Chrome 用户目录。默认 .chrome-profiles/<shop>",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="采集文件输出目录。默认 captures/<shop>",
    )
    parser.add_argument(
        "--match",
        action="append",
        default=[],
        help="只记录 URL 中包含该文本的请求，可重复传入。",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="记录全部网络请求。用于排查订单接口是否在非 PDD 域名或特殊路径。",
    )
    parser.add_argument(
        "--save-body",
        action="store_true",
        help="保存文本/JSON 响应体摘要。响应里可能含敏感数据，默认关闭。",
    )
    parser.add_argument(
        "--body-limit",
        type=int,
        default=12000,
        help="请求参数和响应体最大保存字符数，默认 12000。",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="实时打印捕获到的请求，方便确认是否已经抓到目标接口。",
    )
    parser.add_argument(
        "--stream",
        action="store_true",
        help="实时写入 traffic-*.ndjson，避免中途异常导致采集丢失。",
    )
    parser.add_argument(
        "--reload-existing",
        action="store_true",
        help="监听挂好后刷新已打开的 PDD 标签页一次，用于捕获页面初始化接口。",
    )
    parser.add_argument(
        "--no-context-listener",
        action="store_true",
        help="关闭浏览器上下文级 request/response 监听，仅使用单页 CDP 监听。",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="监听启动后等待你按回车，再继续执行后续动作。",
    )
    parser.add_argument(
        "--open-refund",
        action="store_true",
        help="按回车后自动点击当前订单列表里的“退款成功”，用于捕获 window.open 详情页请求。",
    )
    parser.add_argument(
        "--after-open-wait",
        type=float,
        default=8.0,
        help="自动打开退款详情后继续等待秒数，默认 8 秒。",
    )
    return parser.parse_args(argv)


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


def launch_chrome(port: int, profile_dir: Path, url: str) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    subprocess.Popen(
        [
            chrome,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--new-window",
            url,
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


def should_read_response_body(call: Any) -> bool:
    if not call:
        return False
    if call.resource_type not in {"fetch", "xhr"}:
        return False
    if not looks_like_text_response(call.content_type):
        return False
    return True


def is_target_closed_error(exc: Exception) -> bool:
    return "Target page, context or browser has been closed" in str(exc)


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
            result = page.evaluate(OPEN_REFUND_JS)
            print(f"点击退款入口: {result}")
            if not result.get("clicked"):
                continue

            for _ in range(40):
                for context in contexts:
                    for current_page in context.pages:
                        if current_page.is_closed():
                            continue
                        current_url = current_page.url or ""
                        if "aftersales-ssr/detail" in current_url:
                            print(f"已进入退款详情页: {current_url}")
                            try:
                                current_page.wait_for_load_state("domcontentloaded", timeout=3000)
                            except Exception:
                                pass
                            return current_page
                time.sleep(0.5)
        except Exception as exc:
            print(f"自动点击退款入口失败: {exc}")
    return None


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    profile_dir = args.profile_dir or Path(".chrome-profiles") / args.shop
    output_dir = args.output_dir or Path("captures") / args.shop
    matches = () if args.all else tuple(args.match) if args.match else DEFAULT_MATCHES
    capture = ApiCapture(
        output_dir,
        matches,
        args.save_body,
        args.body_limit,
        args.verbose,
        args.stream,
    )
    should_stop = False
    capture_started = False
    PlaywrightError: type[Exception] = RuntimeError

    def request_stop(signum: int, _frame: Any) -> None:
        nonlocal should_stop
        print(f"\n收到退出信号 {signum}，正在保存采集结果...")
        should_stop = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    had_cdp_before_launch = cdp_available(args.port)
    if args.launch and not had_cdp_before_launch:
        launch_chrome(args.port, profile_dir, "about:blank")

    if not cdp_available(args.port):
        print(f"没有检测到开启 CDP 的 Chrome：127.0.0.1:{args.port}")
        print()
        print("你可以这样启动一个专用 Chrome：")
        print(f"  ./pdd-listen {args.shop} --launch")
        print()
        print("如果要使用日常 Chrome 登录态，请先完全退出 Chrome，再手动启动：")
        print(f'  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port={args.port}')
        print(f"然后再运行：")
        print(f"  ./pdd-listen {args.shop}")
        return 1

    print(f"店铺: {args.shop}")
    print(f"监听模式: Chrome CDP 127.0.0.1:{args.port}")
    print(f"采集输出目录: {output_dir.resolve()}")
    if capture.stream_path:
        print(f"实时流量文件: {capture.stream_path.resolve()}")
    print("请在 Chrome 里手动进入订单页、搜索/打开订单。操作完成后按 Ctrl+C 保存并退出。")

    try:
        try:
            from playwright.sync_api import Error as ImportedPlaywrightError
            from playwright.sync_api import sync_playwright
            PlaywrightError = ImportedPlaywrightError
        except ModuleNotFoundError:
            print("\n缺少依赖 playwright。请先执行：")
            print(".venv/bin/pip install -r requirements.txt")
            return 1

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
            capture_started = True
            contexts = browser.contexts
            if not contexts:
                print("已连接 Chrome，但没有找到可监听的浏览器上下文。")
                return 1

            attached_pages: set[int] = set()
            sessions = []

            def attach_page(context: Any, page: Any) -> None:
                page_key = id(page)
                if page_key in attached_pages:
                    return
                attached_pages.add(page_key)

                try:
                    session = context.new_cdp_session(page)
                    session.send("Network.enable")
                except Exception as exc:
                    print(f"监听标签页失败: {page.url} ({exc})")
                    return

                sessions.append(session)
                print(f"已监听标签页: {page.url or '(blank)'}")

                def request_key(cdp_request_id: str) -> str:
                    return f"{page_key}:{cdp_request_id}"

                def safe_listener(callback: Any) -> Any:
                    def wrapped(params: dict[str, Any]) -> None:
                        try:
                            callback(params)
                        except Exception as exc:
                            if should_stop or is_target_closed_error(exc):
                                return
                            if args.verbose:
                                print(f"监听事件跳过: {exc}")

                    return wrapped

                def on_request(params: dict[str, Any]) -> None:
                    request = params.get("request") or {}
                    url = request.get("url") or ""
                    cdp_request_id = params.get("requestId") or ""
                    if not cdp_request_id:
                        return

                    post_data = request.get("postData")
                    if post_data is None and request.get("hasPostData"):
                        try:
                            body_result = session.send(
                                "Network.getRequestPostData",
                                {"requestId": cdp_request_id},
                            )
                            post_data = body_result.get("postData")
                        except UnicodeDecodeError:
                            post_data = "<binary or non-utf8 post body omitted>"
                        except Exception as exc:
                            post_data = f"<post body unavailable: {exc}>"

                    capture.on_cdp_request(
                        request_id=request_key(cdp_request_id),
                        method=request.get("method") or "GET",
                        url=url,
                        resource_type=str(params.get("type") or "").lower(),
                        post_data=post_data,
                        headers=request.get("headers") or {},
                    )

                def on_response(params: dict[str, Any]) -> None:
                    response = params.get("response") or {}
                    cdp_request_id = params.get("requestId") or ""
                    if not cdp_request_id:
                        return
                    headers = response.get("headers") or {}
                    content_type = (
                        headers.get("content-type")
                        or headers.get("Content-Type")
                        or response.get("mimeType")
                    )
                    capture.on_cdp_response(
                        request_id=request_key(cdp_request_id),
                        status=int(response.get("status") or 0),
                        content_type=content_type,
                    )

                def on_finished(params: dict[str, Any]) -> None:
                    cdp_request_id = params.get("requestId") or ""
                    if not cdp_request_id:
                        return
                    key = request_key(cdp_request_id)
                    call = capture.calls.get(key)

                    if should_stop:
                        capture.mark_finished(key)
                        return

                    try:
                        if page.is_closed():
                            capture.mark_finished(key)
                            return
                    except Exception:
                        capture.mark_finished(key)
                        return

                    if capture.save_body and should_read_response_body(call):
                        try:
                            body_result = session.send(
                                "Network.getResponseBody",
                                {"requestId": cdp_request_id},
                            )
                            if body_result.get("base64Encoded"):
                                capture.on_cdp_body(key, "<base64 response body omitted>")
                            else:
                                capture.on_cdp_body(key, body_result.get("body") or "")
                        except Exception as exc:
                            if "Target page, context or browser has been closed" not in str(exc):
                                capture.on_cdp_body(key, f"<body unavailable: {exc}>")
                    capture.mark_finished(key)

                def on_failed(params: dict[str, Any]) -> None:
                    cdp_request_id = params.get("requestId") or ""
                    if not cdp_request_id:
                        return
                    capture.on_cdp_failed(
                        request_id=request_key(cdp_request_id),
                        error_text=params.get("errorText") or "request failed",
                    )

                session.on("Network.requestWillBeSent", safe_listener(on_request))
                session.on("Network.responseReceived", safe_listener(on_response))
                session.on("Network.loadingFinished", safe_listener(on_finished))
                session.on("Network.loadingFailed", safe_listener(on_failed))

            for context in contexts:
                if not args.no_context_listener:
                    context.on("request", capture.on_request)
                    context.on("response", capture.on_response)
                    context.on("requestfailed", capture.on_request_failed)
                    context.on("requestfinished", capture.on_request_finished)
                    print("已启用浏览器上下文级请求监听，可捕获 window.open 新页面请求。")

                for page in context.pages:
                    attach_page(context, page)
                context.on("page", lambda page, bound_context=context: attach_page(bound_context, page))

            if args.reload_existing:
                for context in contexts:
                    for page in context.pages:
                        try:
                            page_url = page.url or ""
                            if "mms.pinduoduo.com" not in page_url:
                                continue
                            if page_url.startswith("about:"):
                                continue
                            print(f"刷新已监听标签页: {page_url}")
                            page.reload(wait_until="domcontentloaded")
                        except Exception as exc:
                            print(f"刷新标签页失败: {exc}")

            if args.launch:
                context = contexts[0]
                page = context.new_page()
                attach_page(context, page)
                page.goto(args.url, wait_until="domcontentloaded")

            print(f"当前已监听 {len(attached_pages)} 个标签页。请在这些 Chrome 标签页里操作。")

            if args.interactive:
                if args.open_refund:
                    print()
                    print("请先在 Chrome 里搜索订单号，确认列表里能看到“退款成功”。")
                    print("然后回到终端按回车；脚本会点击“退款成功”并继续监听详情页请求。")
                else:
                    print()
                    print("请完成页面操作后回到终端按回车，脚本会继续监听直到 Ctrl+C。")
                try:
                    input()
                except EOFError:
                    pass

            if args.open_refund:
                open_refund_detail_page(contexts)
                if args.after_open_wait > 0:
                    print(f"继续监听 {args.after_open_wait:g} 秒，等待详情页 API 完成...")
                    time.sleep(args.after_open_wait)

            while not should_stop:
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    except PlaywrightError as exc:
        if "Target page, context or browser has been closed" in str(exc):
            print("\nChrome 已关闭，正在保存已采集结果。")
        else:
            print("\n连接 Chrome 失败。")
            print(f"错误信息: {exc}")
            return 1
    finally:
        if capture_started or capture.calls:
            json_path, csv_path = capture.save()
            print(f"已保存 JSON: {json_path}")
            print(f"已保存 CSV: {csv_path}")
            print(f"共记录 {len(capture.calls)} 条请求。")
        else:
            capture.close_stream()

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
