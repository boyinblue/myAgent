# -*- coding: utf-8 -*-
"""MyAgent 사진 업로더 — 버전 단일 진실 공급원.

앱 창 제목 · 상단 헤더 · 자동 업데이트 확인이 모두 이 파일의 APP_VERSION 을 읽습니다.
새 버전을 낼 때는 이 값만 올리고(예: 1.1.0 → 1.2.0) 커밋·푸시한 뒤
같은 태그(v1.2.0)로 GitHub Release 에 MyAgentUploader.exe 를 올립니다.
"""

APP_VERSION = "1.1.13"

APP_NAME = "MyAgent 사진 업로더"
GITHUB_REPOSITORY = "boyinblue/myAgent"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPOSITORY}/releases/latest"
EXE_ASSET_NAME = "MyAgentUploader.exe"
LATEST_JSON_ASSET_NAME = "latest.json"


def version_tag(value=None) -> str:
    """'1.1.0' → 'v1.1.0' (이미 v 가 붙어 있으면 그대로)."""
    text = str(APP_VERSION if value is None else value).strip()
    return text if text.lower().startswith("v") else f"v{text}"


def window_title() -> str:
    """`MyAgent 사진 업로더 v1.1.0` — 창 제목과 헤더 라벨이 같이 씁니다."""
    return f"{APP_NAME} v{APP_VERSION}"
