"""실제 브라우저로 접속해 Streamlit 대시보드를 깨어 있게 유지한다.

Streamlit Community Cloud는 12시간 트래픽이 없으면 앱을 재운다. 그런데 HTTP
요청은 트래픽으로 세지 않는다. curl로 받아오는 건 정적 HTML 껍데기뿐이고
파이썬 프로세스는 뜨지 않기 때문이다. 브라우저가 JS를 실행해
/_stcore/stream 웹소켓을 맺어야 비로소 세션이 시작되고, 그게 집계된다.

그래서 성공 판정 기준은 "그 웹소켓이 실제로 열렸는가" 하나다. 콜드 스타트는
환경을 통째로 되살리느라 느리고 가끔 아예 실패하므로, 한 번으로 단정하지 않고
최대 3회까지 새 페이지로 다시 시도한다.
"""

from __future__ import annotations

import os
import sys
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

URL = os.environ.get("APP_URL", "https://lotto007.streamlit.app")

# 앱이 잠들면 대시보드 대신 이 버튼이 뜬다.
WAKE_BUTTON = "Yes, get this app back up!"

# JS가 돌기 시작하면 열리는 웹소켓. 파이썬 프로세스가 떴다는 증거다.
STREAM_PATH = "_stcore/stream"

MAX_ATTEMPTS = 3          # 시도 횟수
RETRY_PAUSE_S = 10        # 실패 후 다음 시도까지 대기
NAV_TIMEOUT_MS = 60_000   # 페이지 열기
BUTTON_WAIT_S = 15        # 웹소켓 또는 깨우기 버튼이 나타날 때까지
STREAM_WAIT_S = 150       # 콜드 스타트 포함 세션 수립 대기


def find_wake_button(page):
    """모든 프레임을 뒤져 깨우기 버튼을 찾는다. 앱이 iframe 안에서 렌더링된다."""
    for frame in page.frames:
        try:
            button = frame.get_by_text(WAKE_BUTTON, exact=False)
            if button.count() > 0:
                return button.first
        except Exception:  # noqa: BLE001 - 스캔 도중 프레임이 떨어져 나갈 수 있다
            continue
    return None


def wait_for(predicate, timeout_s: float, poll_s: float = 1.0) -> bool:
    """predicate가 참이 되거나 시간이 다할 때까지 기다린다."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(poll_s)
    return False


def dump_failure(page, sockets: list[str], attempt: int) -> None:
    """실패했을 때 무엇이 떠 있었는지 남긴다. 다음 진단의 유일한 단서다."""
    try:
        print(f"   현재 주소: {page.url}")
    except Exception as exc:  # noqa: BLE001
        print(f"   현재 주소를 읽지 못함: {type(exc).__name__}: {exc}")

    print(f"   열린 웹소켓 {len(sockets)}개: {sockets or '없음'}")

    for index, frame in enumerate(page.frames):
        try:
            text = " ".join((frame.inner_text("body") or "").split())
        except Exception as exc:  # noqa: BLE001 - 떨어져 나간 프레임은 건너뛴다
            text = f"<읽기 실패: {type(exc).__name__}>"
        print(f"   프레임 {index} ({frame.url[:60]}): {text[:300]}")

    path = f"keep_awake_failure_{attempt}.png"
    try:
        page.screenshot(path=path, full_page=True)
        print(f"   화면 저장: {path}")
    except Exception as exc:  # noqa: BLE001
        print(f"   화면을 저장하지 못함: {type(exc).__name__}: {exc}")


def attempt_wake(browser, attempt: int) -> bool:
    """한 번의 시도. 매번 새 페이지로 시작해 이전 시도의 상태를 끌고 가지 않는다."""
    sockets: list[str] = []
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    page.on("websocket", lambda ws: sockets.append(ws.url))

    def streamed() -> bool:
        return any(STREAM_PATH in url for url in sockets)

    try:
        started = time.monotonic()
        print(f"[시도 {attempt}/{MAX_ATTEMPTS}] {URL} 여는 중")
        try:
            page.goto(URL, timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")
        except PlaywrightTimeout:
            print(f"   페이지가 {NAV_TIMEOUT_MS // 1000}초 안에 응답하지 않음")
            dump_failure(page, sockets, attempt)
            return False

        # 이미 깨어 있으면 웹소켓이 알아서 열린다. 버튼이 없다고 단정하기 전에
        # 둘 중 하나가 나타날 때까지 잠시 기다린다.
        wait_for(lambda: streamed() or find_wake_button(page) is not None, BUTTON_WAIT_S)

        button = find_wake_button(page)
        if button is not None:
            print("   잠들어 있음 — 깨우기 버튼 클릭")
            try:
                button.click(timeout=10_000)
            except Exception as exc:  # noqa: BLE001 - 알리고 계속 기다린다
                print(f"   버튼을 누르지 못함: {type(exc).__name__}: {exc}")
        else:
            print("   이미 깨어 있음" if streamed() else "   깨우기 버튼 없음 — 계속 대기")

        print(f"   세션 수립을 최대 {STREAM_WAIT_S}초 대기")
        ok = wait_for(streamed, STREAM_WAIT_S)
        elapsed = time.monotonic() - started

        if ok:
            stream_url = next(u for u in sockets if STREAM_PATH in u)
            print(f"   성공: {elapsed:.0f}초 만에 세션 수립")
            print(f"   웹소켓: {stream_url}")
            return True

        print(f"   실패: {elapsed:.0f}초 동안 {STREAM_PATH} 웹소켓이 열리지 않음")
        dump_failure(page, sockets, attempt)
        return False
    finally:
        context.close()


def main() -> int:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                if attempt_wake(browser, attempt):
                    return 0
                if attempt < MAX_ATTEMPTS:
                    print(f"   {RETRY_PAUSE_S}초 쉬고 다시 시도")
                    time.sleep(RETRY_PAUSE_S)
        finally:
            browser.close()

    print(f"{MAX_ATTEMPTS}회 모두 실패했습니다.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
