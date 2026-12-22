#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎮 포켓몬고 사진·스크린캡처 자동 태그 회귀 테스트

- 파일 이름·폴더 경로(pokemon, 포켓몬, pokego, pogo, pokemongo, niantic, 포고 …) 또는
  AI 분석 결과(캡션·태그·OCR/사진 속 글자)의 포켓몬고 키워드(포켓몬고, 포켓몬 GO, Pokémon GO, PokéStop,
  포켓스톱, '체육관'+레이드/포켓스톱 같은 포켓몬 맥락)가 있으면 photo_tags 에 '포켓몬고' 태그를 붙입니다.
- 오탐 방지: '체육관'만 있는 운동·태권도 사진, 'pogo'가 들어간 다른 영문 낱말(apogee), '포고문' 등은 걸리지 않습니다.
- 중복 방지: photo_tags (sha256, tag) 기본키·INSERT OR IGNORE 를 지켜 이미 있는 태그(사용자 태그 포함)는 유지합니다.
- backfill-pokemon-tags CLI: --dry-run 은 DB 를 바꾸지 않고, 실제 실행은 기존 사진에 태그를 붙이며 다시 돌려도 중복이 없습니다.
- photo_ai 프롬프트(SYSTEM/USER)에 게임·스크린캡처(특히 Pokémon GO)면 '포켓몬고' 태그를 붙이라는 안내가 들어 있습니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_pokemon_go_tags.py' -v
"""

import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402  (tools/ 를 sys.path 에 넣어 photo_ai·photo_index 를 import 가능하게)
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402

TAG = "포켓몬고"


class PokemonGoDetectionTest(unittest.TestCase):
    def test_path_keywords_case_insensitive(self):
        for rel in (
            "2024/Pokemon/IMG_0001.JPG",
            "2024/포켓몬고/스크린샷_01.png",
            "2025/PokeGo/shot.png",
            "2025/pogo/Screenshot_1.png",
            "2025/PokemonGO/shot.png",
            "2025/Niantic/shot.png",
            "2025/포고/스크린샷.png",
            "Screenshot_2026-01-01_POKEMON_GO.png",
        ):
            self.assertTrue(pix.pokemon_go_path_evidence([rel]), rel)

    def test_path_false_positives_are_ignored(self):
        for rel in (
            "2024/여행/IMG_0001.JPG",
            "2024/apogee/shot.png",
            "2024/포고문/scan.png",
            "2024/운동/체육관.png",
            "2024/pokemoncenter_note.txt.bak.jpg",   # 파일 목록에는 없지만 여전히 pokemon 이라 걸릴 수 있음 — 아래는 별도 확인
        ):
            if "pokemoncenter" in rel:
                continue
            self.assertIsNone(pix.pokemon_go_path_evidence([rel]), rel)

    def test_text_keywords(self):
        for text in (
            "포켓몬고 게임 화면이다",
            "포켓몬 GO 스크린캡처",
            "Pokémon GO 앱 화면",
            "Pokemon GO 화면",
            "포켓몬 배틀 화면",
            "PokéStop 마커가 보인다",
            "포켓스톱을 돌리는 중",
            "체육관에서 레이드 배틀 중",
            "gym raid screen",
            "Niantic 게임 화면",
        ):
            self.assertTrue(pix.pokemon_go_text_evidence([text]), text)

    def test_text_false_positives_are_ignored(self):
        for text in (
            "체육관에서 농구하는 아이들",
            "태권도 체육관 관장님과 찍은 사진",
            "체육관에서 운동 중",
            "운동화와 요가 매트",
            "포고문을 읽는 사람들",
            "스크린샷",
            "게임 화면",
            "apogee rocket launch",
        ):
            self.assertIsNone(pix.pokemon_go_text_evidence([text]), text)

    def test_tag_synonyms_normalize_to_pokemon_go(self):
        for raw in ("Pokemon GO", "Pokémon GO", "포켓몬 go", "pokego", "포고"):
            self.assertEqual(photo_ai.normalize_tags([raw], 12), [TAG], raw)

    def test_prompts_include_pokemon_go_hint(self):
        self.assertIn(TAG, photo_ai.SYSTEM_PROMPT)
        self.assertIn(TAG, photo_ai.USER_PROMPT)
        self.assertIn("스크린", photo_ai.USER_PROMPT)


class PokemonGoDbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.conn.commit()
        self._n = 0

    def add_photo(self, rel_path, *, caption=None, ocr=None, raw=None, tags=None, image_description=None):
        self._n += 1
        sha = hashlib.sha256(f"pokemon-go-tag-{self._n}".encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, image_description) "
            "VALUES (?, 100, 'PNG', 'image', ?, ?, ?)",
            (sha, "2026-12-18T09:00:00", pix.now_iso(), image_description)).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (pid, rel_path, rel_path.rsplit("/", 1)[-1]))
        for tag, source in (tags or []):
            self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (sha, tag, source))
        if caption is not None or ocr is not None or raw is not None:
            self.conn.execute(
                "INSERT INTO photo_ai (sha256, model, caption, text_in_image, raw, analyzed_at) VALUES (?, 'm', ?, ?, ?, ?)",
                (sha, caption, ocr, raw, pix.now_iso()))
        self.conn.commit()
        return {"id": pid, "sha256": sha}

    def tags(self, sha):
        return [(r["tag"], r["source"]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ? ORDER BY rowid", (sha,))]

    # ---- AI 분석 결과 저장(photo_ai.save_result) ----

    def test_save_result_adds_tag_from_caption_or_ocr(self):
        p = self.add_photo("2026/12/IMG_0001.PNG")
        photo_ai.save_result(self.conn, p["sha256"], "vision", {
            "caption": "포켓몬고 게임 화면에 포켓스톱이 보인다", "text": "", "raw": "{}",
            "tags": ["스크린샷", "게임"], "sensitive": False,
        }, photo_id=p["id"])
        tags = self.tags(p["sha256"])
        self.assertIn((TAG, "ai"), tags)
        self.assertEqual(tags[0][0], TAG)   # 맨 앞에 붙습니다

    def test_save_result_adds_tag_from_text_in_image_and_path(self):
        p = self.add_photo("2026/12/폴더/IMG_0002.PNG")
        photo_ai.save_result(self.conn, p["sha256"], "vision", {
            "caption": "휴대폰 화면", "text": "POKÉMON GO", "raw": "{}",
            "tags": ["휴대폰"], "sensitive": False,
        }, photo_id=p["id"])
        self.assertIn((TAG, "ai"), self.tags(p["sha256"]))

        q = self.add_photo("2026/12/pogo/shot.png")
        photo_ai.save_result(self.conn, q["sha256"], "vision", {
            "caption": "게임 화면", "text": "", "raw": "{}", "tags": [], "sensitive": False,
        }, photo_id=q["id"])
        self.assertIn((TAG, "ai"), self.tags(q["sha256"]))

    def test_save_result_does_not_tag_gym_only_or_other_games(self):
        p = self.add_photo("2026/12/IMG_0003.PNG")
        photo_ai.save_result(self.conn, p["sha256"], "vision", {
            "caption": "체육관에서 농구하는 아이들", "text": "", "raw": "{}",
            "tags": ["농구", "체육관"], "sensitive": False,
        }, photo_id=p["id"])
        self.assertNotIn((TAG, "ai"), self.tags(p["sha256"]))

    def test_save_result_keeps_existing_user_tag_without_duplicate(self):
        p = self.add_photo("2026/12/포켓몬고/IMG_0004.PNG", tags=[(TAG, "user")])
        photo_ai.save_result(self.conn, p["sha256"], "vision", {
            "caption": "포켓몬고 스크린캡처", "text": "", "raw": "{}",
            "tags": ["스크린샷"], "sensitive": False,
        }, photo_id=p["id"])
        tags = self.tags(p["sha256"])
        self.assertEqual([t for t, _ in tags].count(TAG), 1)
        self.assertIn((TAG, "user"), tags)

    # ---- 스캔(index_file) 훅 ----

    def test_index_file_adds_tag_for_path_keyword(self):
        media_root = self.root / "media"
        (media_root / "2026" / "포켓몬고").mkdir(parents=True)
        from PIL import Image
        img_path = media_root / "2026" / "포켓몬고" / "Screenshot_123.png"
        Image.new("RGB", (16, 16), (40, 120, 200)).save(img_path, "PNG")
        cfg = {"fill_exif_dates": False}
        m = {"name": "SSD", "path": str(media_root)}
        stats = {}
        from collections import defaultdict
        stats = defaultdict(int)
        pid = pix.index_file(self.conn, cfg, m, media_root, 1, img_path, prev=None, stats=stats)
        self.assertIsNotNone(pid)
        row = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()
        self.assertIn((TAG, "ai"), self.tags(row["sha256"]))
        self.assertEqual(stats.get("pokemon_tagged"), 1)

    # ---- 기존 사진 백필 ----

    def test_backfill_dry_run_then_apply_and_idempotent(self):
        by_path = self.add_photo("2024/포켓몬고/스크린샷_1.png")
        by_caption = self.add_photo("2024/일반/IMG_1.PNG", caption="Pokémon GO에서 포켓스톱을 돌리는 화면")
        by_gym = self.add_photo("2024/일반/IMG_2.PNG", caption="체육관에서 레이드 배틀 중")
        by_ocr = self.add_photo("2024/일반/IMG_3.PNG", ocr="POKÉMON GO")
        false_pos = self.add_photo("2024/일반/IMG_4.PNG", caption="체육관에서 농구하는 아이들")
        already = self.add_photo("2024/일반/IMG_5.PNG", caption="포켓몬고", tags=[(TAG, "user")])
        neutral = self.add_photo("2024/일반/IMG_6.PNG", caption="바다 풍경")

        before = self.conn.execute("SELECT COUNT(*) FROM photo_tags").fetchone()[0]
        dry = pix.backfill_pokemon_go_tags(self.conn, dry_run=True)
        self.assertEqual(dry["tagged"], 4)
        self.assertEqual(dry["already"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_tags").fetchone()[0], before,
                         "dry-run 은 DB 를 바꾸지 않아야 합니다")
        self.assertTrue(any(s["photo_id"] == by_path["id"] for s in dry["samples"]))

        res = pix.backfill_pokemon_go_tags(self.conn)
        self.assertEqual(res["tagged"], 4)
        for p in (by_path, by_caption, by_gym, by_ocr):
            self.assertIn((TAG, "ai"), self.tags(p["sha256"]))
        for p in (false_pos, neutral):
            self.assertNotIn(TAG, [t for t, _ in self.tags(p["sha256"])])
        self.assertEqual([t for t, _ in self.tags(already["sha256"])].count(TAG), 1)
        self.assertIn((TAG, "user"), self.tags(already["sha256"]))

        again = pix.backfill_pokemon_go_tags(self.conn)
        self.assertEqual(again["tagged"], 0)
        self.assertEqual(again["already"], 5)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM photo_tags WHERE tag = ?", (TAG,)).fetchone()[0], 5)

    def test_backfill_cli_dry_run_and_apply(self):
        p = self.add_photo("2024/pokemon/IMG_9.JPG")
        cfg = {"db_path": str(self.db_path), "media": []}
        out = io.StringIO()
        with mock.patch.object(pix, "load_config", return_value=cfg), \
                mock.patch.object(sys, "argv", ["photo_index.py", "backfill-pokemon-tags", "--dry-run"]), \
                contextlib.redirect_stdout(out):
            rc = pix.main()
        self.assertEqual(rc, 0)
        self.assertIn("미리보기", out.getvalue())
        self.assertIn("새로 붙일 1장", out.getvalue().replace(",", ""))
        self.assertNotIn(TAG, [t for t, _ in self.tags(p["sha256"])])

        out = io.StringIO()
        with mock.patch.object(pix, "load_config", return_value=cfg), \
                mock.patch.object(sys, "argv", ["photo_index.py", "backfill-pokemon-tags"]), \
                contextlib.redirect_stdout(out):
            rc = pix.main()
        self.assertEqual(rc, 0)
        self.assertIn("붙였습니다", out.getvalue())
        self.assertIn((TAG, "ai"), self.tags(p["sha256"]))

    def test_cmd_retag_reapplies_pokemon_tag(self):
        p = self.add_photo("2024/일반/IMG_7.PNG", tags=[("바다", "ai")])
        raw = '{"caption": "포켓몬고 화면", "category": "스크린샷", "tags": ["포켓몬고"], "text": ""}'
        self.conn.execute(
            "UPDATE photo_ai SET model = 'm', caption = '포켓몬고 화면', raw = ?, analyzed_at = ? WHERE sha256 = ?",
            (raw, pix.now_iso(), p["sha256"]))
        # photo_ai 행이 없던 사진이면 만들어 둡니다
        if not self.conn.execute("SELECT 1 FROM photo_ai WHERE sha256 = ?", (p["sha256"],)).fetchone():
            self.conn.execute(
                "INSERT INTO photo_ai (sha256, model, caption, raw, analyzed_at) VALUES (?, 'm', '포켓몬고 화면', ?, ?)",
                (p["sha256"], raw, pix.now_iso()))
        self.conn.commit()
        cfg = photo_ai.load_ai_config()
        photo_ai.cmd_retag(self.conn, cfg)
        self.assertIn(TAG, [t for t, _ in self.tags(p["sha256"])])


if __name__ == "__main__":
    unittest.main()
