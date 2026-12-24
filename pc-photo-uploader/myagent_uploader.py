#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MyAgent 사진 업로더 (MyAgentUploader.exe) — 진입점.

외장하드의 사진·동영상을 myAgent 서버 사진 보관함과 sha256 으로 대조해
  · 서버에 없는 파일 → 업로드 목록
  · 서버에 이미 있는 파일 → 외장하드에서 삭제 가능 목록 (기본은 휴지통으로 이동)
  · 서버에서 지운 파일(photo_trash) → 다시 올리지 않도록 별도 표시
으로 나눠 보여 주는 Windows 데스크톱 앱입니다.
"""

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gui import main  # noqa: E402

if __name__ == "__main__":
    main()
