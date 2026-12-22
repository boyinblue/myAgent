#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""카카오톡 알림(나에게 보내기)용 로그인. 토큰은 credentials/kakao/token.json 에만 저장합니다.

준비(README 의 "카카오톡 알림" 참고): .env 에 KAKAO_REST_API_KEY, KAKAO_CLIENT_SECRET 입력

    python tools/kakao_login.py            # 로그인하고 토큰 저장
    python tools/kakao_login.py --status   # 설정 상태 확인
    python tools/kakao_login.py --test     # 나와의 채팅으로 시험 메시지 1통 발송
"""

import argparse
import getpass
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "content-crawler"))
from utils.kakao_notifier import AUTH_URL, KakaoError, KakaoNotifier  # noqa: E402
from utils.secrets import get_secret, load_environment  # noqa: E402

DEFAULT_REDIRECT_URI = "http://localhost:8899/kakao"


def authorize_url(rest_api_key: str, redirect_uri: str, state: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "response_type": "code", "client_id": rest_api_key, "redirect_uri": redirect_uri,
        "scope": "talk_message", "state": state,
    })


def code_from_url(url: str, state: str) -> str:
    """로그인 뒤 이동한 주소에서 인가 코드를 꺼냅니다."""
    query = parse_qs(urlsplit(url.strip()).query)
    if query.get("error"):
        raise KakaoError(f"로그인이 취소됐거나 실패했습니다 ({query['error'][0]})")
    if not query.get("code"):
        raise KakaoError("주소에 code 가 없습니다. 동의를 마치고 이동한 뒤의 주소창 전체 주소를 붙여 넣으세요")
    if query.get("state") != [state]:
        raise KakaoError("다른 실행에서 연 로그인의 주소입니다. 위에 나온 주소를 새로 열어 동의하세요")
    return query["code"][0]


def ask_code(state: str) -> str:
    while True:   # 잘못 붙여 넣으면 이유를 알리고 다시 받음 (그만두려면 Ctrl+C)
        try:
            return code_from_url(getpass.getpass("주소: "), state)
        except KakaoError as exc:
            print(f"[!] {exc}")


def show_status(notifier: KakaoNotifier) -> int:
    data = notifier._load()
    print(f"REST API 키: {'있음' if notifier.rest_api_key else '없음'}")
    print(f"클라이언트 시크릿: {'있음' if notifier.client_secret else '없음'}")
    if data.get("needs_login"):
        print("로그인: 만료됨 (다시 로그인하세요)")
    elif data.get("refresh_token"):
        days = max(0, int((data.get("refresh_expires_at", 0) - time.time()) // 86400))
        print(f"로그인: 됨 (약 {days}일 남음, 자동 연장)")
    else:
        print("로그인: 안 됨")
    print(f"카카오톡 알림: {'켜짐' if notifier.is_configured() else '꺼짐'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="설정 상태 확인")
    group.add_argument("--test", action="store_true", help="시험 메시지 1통 발송")
    args = parser.parse_args()

    load_environment()
    notifier = KakaoNotifier()
    if args.status:
        return show_status(notifier)
    if args.test:
        if not notifier.is_configured():
            print("[!] 카카오톡 알림이 설정되지 않았습니다. --status 로 확인하세요.")
            return 1
        return 0 if notifier.send_message("🔔 테스트 메시지\nmyAgent 카카오톡 알림이 정상 동작합니다.") else 1

    if not notifier.rest_api_key:
        print("[!] .env 에 KAKAO_REST_API_KEY 를 먼저 넣으세요.")
        return 1
    redirect_uri = (get_secret("KAKAO_REDIRECT_URI") or DEFAULT_REDIRECT_URI).strip()
    state = secrets.token_urlsafe(16)
    print("\n1) 아래 주소를 브라우저에서 열고 카카오 로그인 후 '카카오톡 메시지 전송'에 동의하세요.\n")
    print(authorize_url(notifier.rest_api_key, redirect_uri, state))
    try:
        print(f"\n2) {redirect_uri} 로 이동하며 '연결할 수 없음'이 나오면 정상입니다.")
        print("   그때 주소창의 전체 주소를 복사해 붙여 넣으세요 (입력한 글자는 보이지 않습니다).\n")
        code = ask_code(state)
        notifier.login(code, redirect_uri)
    except (KeyboardInterrupt, EOFError):
        print("\n[i] 취소했습니다.")
        return 1
    except (KakaoError, OSError) as exc:
        print(f"[!] 로그인 실패: {exc}")
        return 1
    print("[+] 로그인 완료. 시험 발송: python tools/kakao_login.py --test")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
