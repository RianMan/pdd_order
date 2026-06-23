#!/usr/bin/env python3
"""Open local Chrome and capture PDD merchant API calls.

This first step records browser network traffic while the operator manually
logs in and uses the merchant backend. It intentionally relies on the user's
authorized browser session and does not attempt to bypass login or verification.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    from playwright.sync_api import Request, Response


DEFAULT_URL = "https://mms.pinduoduo.com/"
DEFAULT_MATCHES = (
    "mms.pinduoduo.com",
    "pinduoduo.com",
    "order",
    "trade",
    "after_sale",
    "shipping",
    "api",
)
SENSITIVE_QUERY_KEYS = re.compile(
    r"(token|access|auth|session|cookie|sign|signature|secret|password|anti|verify)",
    re.IGNORECASE,
)
SENSITIVE_HEADER_KEYS = re.compile(
    r"(authorization|cookie|token|secret|password|set-cookie)",
    re.IGNORECASE,
)


@dataclass
class CapturedCall:
    request_id: int | str
    started_at: str
    method: str
    url: str
    resource_type: str
    post_data: str | None = None
    status: int | None = None
    content_type: str | None = None
    failed: str | None = None
    response_body: str | None = None
    finished_at: str | None = None
    elapsed_ms: int | None = None
    request_headers: dict[str, str] = field(default_factory=dict)


class ApiCapture:
    def __init__(
        self,
        output_dir: Path,
        matches: tuple[str, ...],
        save_body: bool,
        body_limit: int,
        verbose: bool = False,
        stream: bool = False,
    ) -> None:
        self.output_dir = output_dir
        self.matches = tuple(item.lower() for item in matches if item)
        self.save_body = save_body
        self.body_limit = body_limit
        self.verbose = verbose
        self.calls: dict[int | str, CapturedCall] = {}
        self.started_monotonic: dict[int | str, float] = {}
        self.stream_path: Path | None = None
        self._stream_file = None

        if stream:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self.stream_path = self.output_dir / f"traffic-{stamp}.ndjson"
            self._stream_file = self.stream_path.open("a", encoding="utf-8")

    def should_capture(self, url: str) -> bool:
        if not self.matches:
            return True
        target = url.lower()
        return any(item in target for item in self.matches)

    def on_request(self, request: "Request") -> None:
        try:
            if not self.should_capture(request.url):
                return

            request_id = id(request)
            self.started_monotonic[request_id] = time.monotonic()
            self.calls[request_id] = CapturedCall(
                request_id=request_id,
                started_at=now_iso(),
                method=request.method,
                url=redact_url(request.url),
                resource_type=request.resource_type,
                post_data=trim_text(safe_request_post_data(request), self.body_limit),
                request_headers=redact_headers(request.headers),
            )
            if self.verbose:
                print(f"[REQ] {request.method:>4} {redact_url(request.url)}")
            self.write_stream_event("request", request_id)
        except Exception as exc:
            if self.verbose:
                print(f"[REQ skipped] {exc}")

    def on_response(self, response: "Response") -> None:
        try:
            request = response.request
            request_id = id(request)
            if request_id not in self.calls:
                return

            call = self.calls[request_id]
            call.status = response.status
            call.content_type = response.headers.get("content-type")
            if self.verbose:
                print(f"[RES] {response.status:>4} {call.method:>4} {call.url}")
            self.write_stream_event("response", request_id)

            if (
                self.save_body
                and request.resource_type in {"fetch", "xhr", "document"}
                and looks_like_text_response(call.content_type)
            ):
                try:
                    call.response_body = trim_text(response.text(), self.body_limit)
                except Exception as exc:
                    call.response_body = f"<body unavailable: {exc}>"
                self.write_stream_event("body", request_id)
        except Exception as exc:
            if self.verbose:
                print(f"[RES skipped] {exc}")

    def on_request_failed(self, request: "Request") -> None:
        try:
            request_id = id(request)
            if request_id not in self.calls:
                return
            failure = request.failure
            self.calls[request_id].failed = failure or "request failed"
            self.mark_finished(request_id)
        except Exception as exc:
            if self.verbose:
                print(f"[FAILED skipped] {exc}")

    def on_request_finished(self, request: "Request") -> None:
        try:
            self.mark_finished(id(request))
        except Exception as exc:
            if self.verbose:
                print(f"[FINISHED skipped] {exc}")

    def on_cdp_request(
        self,
        request_id: str,
        method: str,
        url: str,
        resource_type: str,
        post_data: str | None,
        headers: dict[str, Any],
    ) -> None:
        if not self.should_capture(url):
            return

        self.started_monotonic[request_id] = time.monotonic()
        self.calls[request_id] = CapturedCall(
            request_id=request_id,
            started_at=now_iso(),
            method=method,
            url=redact_url(url),
            resource_type=resource_type,
            post_data=trim_text(post_data, self.body_limit),
            request_headers=redact_headers({str(k): str(v) for k, v in headers.items()}),
        )
        if self.verbose:
            print(f"[REQ] {method:>4} {redact_url(url)}")
        self.write_stream_event("request", request_id)

    def on_cdp_response(
        self,
        request_id: str,
        status: int,
        content_type: str | None,
    ) -> None:
        if request_id not in self.calls:
            return
        call = self.calls[request_id]
        call.status = status
        call.content_type = content_type
        if self.verbose:
            print(f"[RES] {status:>4} {call.method:>4} {call.url}")
        self.write_stream_event("response", request_id)

    def on_cdp_body(self, request_id: str, body: str) -> None:
        if request_id not in self.calls:
            return
        self.calls[request_id].response_body = trim_text(body, self.body_limit)
        self.write_stream_event("body", request_id)

    def on_cdp_failed(self, request_id: str, error_text: str) -> None:
        if request_id not in self.calls:
            return
        self.calls[request_id].failed = error_text
        self.mark_finished(request_id)

    def mark_finished(self, request_id: int | str) -> None:
        if request_id not in self.calls:
            return
        call = self.calls[request_id]
        if call.finished_at:
            return
        call.finished_at = now_iso()
        started = self.started_monotonic.get(request_id)
        if started is not None:
            call.elapsed_ms = int((time.monotonic() - started) * 1000)
        self.write_stream_event("finished", request_id)

    def write_stream_event(self, event: str, request_id: int | str) -> None:
        if self._stream_file is None or request_id not in self.calls:
            return
        row = asdict(self.calls[request_id])
        row["_event"] = event
        row["_written_at"] = now_iso()
        self._stream_file.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._stream_file.flush()

    def close_stream(self) -> None:
        if self._stream_file is None:
            return
        self._stream_file.close()
        self._stream_file = None

    def save(self) -> tuple[Path, Path]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        json_path = self.output_dir / f"api-calls-{stamp}.json"
        csv_path = self.output_dir / f"api-calls-{stamp}.csv"

        rows = [asdict(call) for call in self.calls.values()]
        rows.sort(key=lambda item: item["started_at"])

        json_path.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        with csv_path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(
                file,
                fieldnames=[
                    "started_at",
                    "method",
                    "status",
                    "resource_type",
                    "elapsed_ms",
                    "url",
                    "post_data",
                    "content_type",
                    "failed",
                ],
            )
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {
                        "started_at": row["started_at"],
                        "method": row["method"],
                        "status": row["status"],
                        "resource_type": row["resource_type"],
                        "elapsed_ms": row["elapsed_ms"],
                        "url": row["url"],
                        "post_data": row["post_data"],
                        "content_type": row["content_type"],
                        "failed": row["failed"],
                    }
                )

        self.close_stream()
        return json_path, csv_path


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def trim_text(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    if len(value) <= limit:
        return value
    return value[:limit] + f"... <trimmed {len(value) - limit} chars>"


def safe_request_post_data(request: Any) -> str | None:
    try:
        return request.post_data
    except UnicodeDecodeError:
        return "<binary or non-utf8 post body omitted>"
    except Exception as exc:
        return f"<post body unavailable: {exc}>"


def looks_like_text_response(content_type: str | None) -> bool:
    if not content_type:
        return False
    content_type = content_type.lower()
    return any(
        marker in content_type
        for marker in ("json", "text", "x-www-form-urlencoded")
    )


def redact_url(url: str) -> str:
    parts = urlsplit(url)
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        query.append((key, "<redacted>" if SENSITIVE_QUERY_KEYS.search(key) else value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        key: "<redacted>" if SENSITIVE_HEADER_KEYS.search(key) else value
        for key, value in headers.items()
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Open Chrome and capture PDD merchant network API calls."
    )
    parser.add_argument("--shop", required=True, help="店铺标识，例如 shop01 或 pdd-store-a")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"启动后打开的地址，默认 {DEFAULT_URL}")
    parser.add_argument(
        "--profile-dir",
        type=Path,
        help="Chrome 用户数据目录。默认使用 .profiles/<shop>",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="采集文件输出目录。默认使用 captures/<shop>",
    )
    parser.add_argument(
        "--match",
        action="append",
        default=[],
        help="只记录 URL 中包含该文本的请求，可重复传入。默认记录 PDD/order/api 相关请求。",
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
        "--channel",
        default="chrome",
        help="Playwright 浏览器通道，默认 chrome，使用本机 Chrome。",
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
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    profile_dir = args.profile_dir or Path(".profiles") / args.shop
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

    profile_dir.mkdir(parents=True, exist_ok=True)

    print(f"店铺: {args.shop}")
    print(f"Chrome 用户目录: {profile_dir.resolve()}")
    print(f"采集输出目录: {output_dir.resolve()}")
    if capture.stream_path:
        print(f"实时流量文件: {capture.stream_path.resolve()}")
    print("操作完成后按 Ctrl+C 保存并退出。")

    try:
        try:
            from playwright.sync_api import Error as ImportedPlaywrightError
            from playwright.sync_api import sync_playwright
            PlaywrightError = ImportedPlaywrightError
        except ModuleNotFoundError:
            print("\n缺少依赖 playwright。请先执行：")
            print("python3 -m venv .venv")
            print("source .venv/bin/activate")
            print("pip install -r requirements.txt")
            return 1

        with sync_playwright() as playwright:
            capture_started = True
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel=args.channel,
                headless=False,
                accept_downloads=True,
                no_viewport=True,
            )
            context.on("request", capture.on_request)
            context.on("response", capture.on_response)
            context.on("requestfailed", capture.on_request_failed)
            context.on("requestfinished", capture.on_request_finished)

            page = context.pages[0] if context.pages else context.new_page()
            page.goto(args.url, wait_until="domcontentloaded")

            while not should_stop:
                time.sleep(0.5)

            try:
                context.close()
            except Exception as exc:
                print("浏览器连接已关闭，跳过关闭步骤，继续保存采集结果。")
                print(f"关闭提示: {exc}")
    except KeyboardInterrupt:
        pass
    except PlaywrightError as exc:
        print("\n启动 Chrome 失败。请确认已安装 Google Chrome，并已执行 pip install -r requirements.txt。")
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
