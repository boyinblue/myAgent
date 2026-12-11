#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""브라우저에 저장된 네이버 로그인 쿠키를 읽어 루트 .env의 NAVER_COOKIE에 넣습니다.

쿠키 값은 화면에 출력하지 않습니다. 브라우저에서 네이버에 로그인한 상태여야 합니다.

    pip install browser-cookie3
    python tools/set_naver_cookie.py                # 크롬
    python tools/set_naver_cookie.py --browser chromium
    python tools/set_naver_cookie.py --browser firefox
"""

import argparse
import sys
from pathlib import Path

REQUIRED = ("NID_AUT", "NID_SES")


def load_naver_cookies(browser: str) -> dict:
    try:
        import browser_cookie3
    except ImportError:
        sys.exit("[!] browser-cookie3가 필요합니다: pip install browser-cookie3")

    loader = getattr(browser_cookie3, browser, None)
    if loader is None:
        sys.exit(f"[!] 지원하지 않는 브라우저: {browser}")
    try:
        jar = loader(domain_name="naver.com")
    except Exception as e:
        sys.exit(f"[!] {browser} 쿠키를 읽지 못했습니다 (브라우저를 닫고 다시 시도): {e}")

    cookies = {}
    for c in jar:
        if c.domain.endswith("naver.com") and c.value:
            cookies[c.name] = c.value
    return cookies


def update_env(env_path: Path, cookie_value: str) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    new_line = f"NAVER_COOKIE={cookie_value}"
    replaced = False
    for i, line in enumerate(lines):
        if line.strip().startswith("NAVER_COOKIE="):
            lines[i] = new_line
            replaced = True
    if not replaced:
        # Naver 섹션(NAVER_CLIENT_SECRET/ID 바로 뒤)에 넣고, 없으면 맨 끝에 추가
        anchor = None
        for key in ("NAVER_CLIENT_SECRET=", "NAVER_CLIENT_ID="):
            anchor = next((i for i, l in enumerate(lines) if l.strip().startswith(key)), None)
            if anchor is not None:
                break
        if anchor is None:
            lines.append(new_line)
        else:
            lines.insert(anchor + 1, new_line)
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--browser", default="chrome", help="chrome | chromium | firefox | edge | brave")
    args = parser.parse_args()

    cookies = load_naver_cookies(args.browser)
    missing = [name for name in REQUIRED if name not in cookies]
    if missing:
        print(f"[!] 로그인 쿠키({', '.join(missing)})가 없습니다.")
        print(f"    {args.browser}에서 네이버에 로그인한 뒤 다시 실행하세요.")
        return 1

    cookie_value = "; ".join(f"{k}={v}" for k, v in cookies.items())
    env_path = Path(__file__).resolve().parents[1] / ".env"
    update_env(env_path, cookie_value)
    print(f"[+] NAVER_COOKIE 저장 완료: {env_path} (쿠키 {len(cookies)}개, 값은 표시하지 않음)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
