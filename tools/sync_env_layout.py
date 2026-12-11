#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""루트 .env를 .env.example과 같은 구조(섹션·순서·주석)로 다시 정리합니다.

- 값은 기존 .env의 값을 그대로 사용하고, 화면에 출력하지 않습니다.
- .env에 없는 키는 주석(# KEY=예시값)으로 넣어 지금 동작을 바꾸지 않습니다.
- .env.example에 없는 키는 맨 아래 "기타" 섹션에 보존합니다.
- 실행 전 .env를 .env.bak으로 백업합니다.

    python tools/sync_env_layout.py           # 정리 실행
    python tools/sync_env_layout.py --check   # 바꾸지 않고 차이만 확인
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

KEY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def parse_env(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = KEY_RE.match(line)
        if m:
            values[m.group(1)] = m.group(2)
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="파일을 바꾸지 않고 키 차이만 출력")
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    env_path = root / ".env"
    example_path = root / ".env.example"
    if not env_path.exists():
        sys.exit(f"[!] .env가 없습니다: {env_path}")
    if not example_path.exists():
        sys.exit(f"[!] .env.example이 없습니다: {example_path}")

    current = parse_env(env_path)
    template_lines = example_path.read_text(encoding="utf-8").splitlines()

    out, used, empty_keys = [], set(), []
    for line in template_lines:
        m = KEY_RE.match(line) if not line.lstrip().startswith("#") else None
        if not m:
            out.append(line)
            continue
        key = m.group(1)
        if key in current:
            out.append(f"{key}={current[key]}")
            used.add(key)
        else:
            # 빈 값이 기본값을 덮어쓰지 않도록 주석으로 남깁니다 (지금 동작 유지)
            out.append(f"# {key}={m.group(2)}")
            empty_keys.append(key)

    extra = [k for k in current if k not in used]
    if extra:
        out += ["", "# -----------------------------", "# 기타 (.env.example에 없는 항목)", "# -----------------------------"]
        out += [f"{k}={current[k]}" for k in extra]

    print(f"[i] 유지된 키: {len(used)}개")
    if empty_keys:
        print(f"[i] .env에 없어 주석으로 추가될 키: {', '.join(empty_keys)}")
    if extra:
        print(f"[i] 기타 섹션으로 옮겨질 키: {', '.join(extra)}")
    if args.check:
        return 0

    shutil.copy2(env_path, env_path.with_name(".env.bak"))
    env_path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    print(f"[+] .env 정리 완료 (백업: {env_path.with_name('.env.bak')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
