#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📚 앨범 · 아이폰 앨범 보기 · 아이폰 삭제 동기화 회귀 테스트

- 삭제 목록(/api/phone/deleted)은 확실히 정리한 사진만: 살아 있는 사본 · 되돌린 사진 · 사본만 정리한 사진 ·
  기록 없이 사라진 사진은 절대 넣지 않는다 (아이폰 사진이 잘못 지워지는 것을 막음)
- 앨범 만들기·지우기는 관리자만, 기기 토큰으로는 만들 수 없다
- 아이폰에는 민감·숨김 사진이 나오지 않는다

실행: cd web-dashboard/tests && python3 -m unittest test_photo_albums -v
"""

import unittest

import test_phone_cleanup as base
import _login_helper as login
import photo_albums
import photo_index as pix
from unittest import mock


class AlbumTestCase(base.PhoneCleanupTest):
    def setUp(self):
        super().setUp()
        photo_albums._cache.clear()
        base.photos._data_stamp_cache.update(path=None, at=0.0, value=None)

    def run_sql(self, sql, params=()):
        conn = self.db()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def admin(self):
        login.login_viewer(self.client)
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = base.time.time()

    def phone(self, path, token=base.TOKEN):
        return self.client.get(path, headers=self.auth(token))

    # ---- 삭제 목록 ----
    def sent(self, asset, **kw):
        pid = self.add_photo("2026-12-19T10:00:00", **kw)
        self.upload(asset, self.sha_of(pid))
        return pid

    def trash(self, pid, kept=None, *, gone=True, restored=None, purged=None):
        self.run_sql("""INSERT INTO photo_trash (batch, reason, sha256, photo_id, media_id, rel_path, trash_rel_path,
                            kept_photo_id, moved_at, restored_at, purged_at)
                        VALUES ('b', 'manual', ?, ?, 1, 'Pictures/x.jpg', '.photo_trash/b/x.jpg', ?, ?, ?, ?)""",
                     (self.sha_of(pid), pid, kept, pix.now_iso(), restored, purged))
        if gone:
            self.run_sql("UPDATE photo_files SET missing = 1 WHERE photo_id = ?", (pid,))

    def deleted(self, device=base.DEVICE):
        resp = self.phone(f"/api/phone/deleted?device_id={device}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return {i["asset_id"]: (i["kept"], i["kept_asset_ids"]) for i in resp.get_json()["items"]}

    def deleted_items(self, device=base.DEVICE):
        resp = self.phone(f"/api/phone/deleted?device_id={device}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return {i["asset_id"]: i for i in resp.get_json()["items"]}


for _name in [n for n in dir(base.PhoneCleanupTest) if n.startswith("test_")]:
    setattr(AlbumTestCase, _name, None)   # 도우미만 물려받고 그쪽 시험은 다시 돌리지 않습니다


class DeletedTest(AlbumTestCase):
    def test_deleted_and_purged(self):
        self.trash(self.sent("A"))
        self.trash(self.sent("B"), purged=pix.now_iso())
        self.sent("LIVE")
        self.assertEqual(self.deleted(), {"A": (False, []), "B": (False, [])})
        self.assertEqual(self.deleted(base.OTHER_DEVICE), {})

    def test_photo_row_removed_after_purge(self):
        for asset, same in (("A", False), ("COPY", True)):
            pid = self.sent(asset)
            self.trash(pid, pid if same else None, purged=pix.now_iso())
            self.run_sql("DELETE FROM photo_files WHERE photo_id = ?", (pid,))
            self.run_sql("DELETE FROM photos WHERE id = ?", (pid,))
        self.assertEqual(self.deleted(), {"A": (False, [])})

    def test_never_lists_uncertain(self):
        self.trash(self.sent("live-copy"), gone=False)
        self.trash(self.sent("restored"), restored=pix.now_iso())
        copy = self.sent("copy-only")          # 사본만 정리했는데 남긴 파일이 디스크에서 안 보임
        self.trash(copy, copy)
        lost = self.sent("lost")               # 휴지통 기록 없이 사라짐
        self.run_sql("UPDATE photo_files SET missing = 1 WHERE photo_id = ?", (lost,))
        self.assertEqual(self.deleted(), {})

    def test_kept_photo(self):
        keeper = self.add_photo("2026-12-19T10:00:00")
        self.trash(self.sent("server-only"), keeper)
        phone_keeper = self.sent("K")
        self.trash(self.sent("on-phone"), phone_keeper)
        self.assertEqual(self.deleted(), {"server-only": (True, []), "on-phone": (True, ["K"])})
        self.trash(keeper)                     # 남긴 사진까지 지우면 완전히 지운 사진
        self.assertEqual(self.deleted()["server-only"], (False, []))

    def test_lost_keeper_is_not_treated_as_deleted(self):
        keeper = self.add_photo("2026-12-19T10:00:00")
        self.trash(self.sent("A"), keeper)
        self.run_sql("UPDATE photo_files SET missing = 1 WHERE photo_id = ?", (keeper,))
        self.assertEqual(self.deleted(), {"A": (True, [])})

    def test_auth(self):
        self.admin()
        self.assertEqual(self.phone("/api/phone/deleted?device_id=x", token=None).status_code, 401)
        self.assertEqual(self.phone("/api/phone/deleted").status_code, 400)


class AlbumsTest(AlbumTestCase):
    def setUp(self):
        super().setUp()
        self.old = self.add_photo("2025-03-01T10:00:00")
        self.new = self.add_photo("2026-12-19T10:00:00")
        self.mid = self.add_photo("2026-11-19T10:00:00")
        self.secret = self.add_photo("2026-12-20T10:00:00")
        self.run_sql("INSERT INTO photo_flags (sha256, sensitive) VALUES (?, 1)", (self.sha_of(self.secret),))
        self.run_sql("INSERT INTO photo_flags (sha256, liked) VALUES (?, 1)", (self.sha_of(self.mid),))
        for pid, tag in ((self.old, "대만여행"), (self.new, "가오슝"), (self.secret, "가오슝")):
            self.run_sql("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (self.sha_of(pid), tag))

    def create(self, **body):
        return self.client.post("/api/photos/albums", json=body)

    def items(self, kind, key, **kw):
        query = "&".join(f"{k}={v}" for k, v in kw.items())
        return self.phone(f"/api/phone/albums/photos?kind={kind}&key={key}&{query}").get_json()

    def test_date_albums(self):
        data = self.phone("/api/phone/albums").get_json()
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in data["years"]],
                         [("2026", 2, self.mid), ("2025", 1, self.old)])
        self.assertEqual([a["title"] for a in data["months"]], ["2026.12", "2026.11", "2025.03"])
        self.assertEqual([i["id"] for i in self.items("year", "2026")["items"]], [self.new, self.mid])
        page = self.items("year", "2026", page=2, per_page=1)
        self.assertEqual((page["total"], [i["id"] for i in page["items"]]), (2, [self.mid]))
        self.assertEqual([i["id"] for i in self.items("month", "2025-03")["items"]], [self.old])
        self.assertEqual(self.phone("/api/phone/albums/photos?kind=x&key=1").status_code, 400)

    def test_topic_album(self):
        self.admin()
        made = self.create(title="대만", tags=["#대만여행", "가오슝"]).get_json()
        self.assertEqual(made["count"], 2)
        login.logout(self.client)
        self.assertEqual(self.phone("/api/phone/albums").get_json()["topics"][0]["count"], 2)
        self.assertEqual([i["id"] for i in self.items("topic", made["id"])["items"]], [self.new, self.old])
        self.assertEqual(self.items("topic", 999)["total"], 0)
        self.admin()
        listed = self.client.get(f"/api/photos?album={made['id']}").get_json()
        self.assertEqual({i["id"] for i in listed["items"]}, {self.new, self.old})
        self.assertEqual(self.client.get("/api/photos?album=abc").get_json()["total"], 0)
        self.assertEqual(self.client.delete(f"/api/photos/albums/{made['id']}").status_code, 200)
        self.assertEqual(self.client.get("/api/photos/albums").get_json()["topics"], [])

    def test_only_admin_creates(self):
        self.assertEqual(self.client.post("/api/photos/albums", json={"title": "x"}, headers=self.auth()).status_code, 401)
        login.login_viewer(self.client)
        self.assertEqual(self.create(title="x").status_code, 403)
        self.assertEqual(self.client.delete("/api/photos/albums/1").status_code, 403)
        self.admin()
        self.assertEqual(self.create(title=" ").status_code, 400)

    def test_phone_images(self):
        with base.tempfile.TemporaryDirectory() as tmp, base.mock.patch.object(pix, "THUMB_DIR", base.Path(tmp), create=True):
            self.assertEqual(self.phone(f"/api/phone/photos/{self.new}/image?size=s").status_code, 200)
        self.assertEqual(self.phone(f"/api/phone/photos/{self.secret}/image").status_code, 404)
        self.assertEqual(self.phone(f"/api/phone/photos/{self.new}/image", token="wrong-token-0123456789").status_code, 401)
        self.assertEqual(self.phone(f"/api/phone/photos/{self.new}/video").status_code, 404)   # 동영상이 아님
        self.assertEqual(self.phone(f"/api/photos/{self.new}/image?size=l").status_code, 401)  # 원래 경로는 그대로 막힘


class PhoneYearLimitTest(AlbumTestCase):
    """아이폰 앱 연도·월 앨범은 2016년 이후만 — 웹 대시보드는 제한 없이 그대로."""

    def setUp(self):
        super().setUp()
        self.y2015 = self.add_photo("2015-12-31T23:00:00")
        self.y2016 = self.add_photo("2016-01-01T00:00:00")
        self.y2026 = self.add_photo("2026-12-19T10:00:00")
        for pid in (self.y2015, self.y2026):
            self.run_sql("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '옛날', 'user')", (self.sha_of(pid),))

    def create(self, **body):
        return self.client.post("/api/photos/albums", json=body)

    def test_phone_albums_hide_years_before_2016(self):
        data = self.phone("/api/phone/albums").get_json()
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in data["years"]],
                         [("2026", 1, self.y2026), ("2016", 1, self.y2016)])
        self.assertEqual([a["key"] for a in data["months"]], ["2026-12", "2016-01"])

    def test_phone_album_photos_block_before_2016(self):
        for kind, key in (("year", "2015"), ("month", "2015-12")):
            resp = self.phone(f"/api/phone/albums/photos?kind={kind}&key={key}")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"items": [], "total": 0, "page": 1})
        # 경계인 2016년과 그 이후는 그대로 조회됩니다
        self.assertEqual([i["id"] for i in self.phone("/api/phone/albums/photos?kind=year&key=2016").get_json()["items"]],
                         [self.y2016])
        self.assertEqual([i["id"] for i in self.phone("/api/phone/albums/photos?kind=month&key=2016-01").get_json()["items"]],
                         [self.y2016])
        self.assertEqual([i["id"] for i in self.phone("/api/phone/albums/photos?kind=year&key=2026").get_json()["items"]],
                         [self.y2026])

    def test_web_dashboard_keeps_all_years(self):
        self.phone("/api/phone/albums")   # 아이폰 조회가 공용 캐시를 2016년 이후로 좁혀 두지 않아야 합니다
        self.admin()
        photo_albums._cache.clear()
        base.photos._data_stamp_cache.update(path=None, at=0.0, value=None)
        data = self.client.get("/api/photos/albums").get_json()
        self.assertEqual([a["key"] for a in data["years"]], ["2026", "2016", "2015"])
        self.assertEqual([a["key"] for a in data["months"]], ["2026-12", "2016-01", "2015-12"])
        conn = self.db()
        try:
            years, months = photo_albums._date_albums(conn)
        finally:
            conn.close()
        self.assertEqual([a["key"] for a in years], ["2026", "2016", "2015"])
        self.assertEqual([a["key"] for a in months], ["2026-12", "2016-01", "2015-12"])

    def test_topic_album_unchanged_for_phone(self):
        self.admin()
        made = self.create(title="옛날", tags=["옛날"]).get_json()
        login.logout(self.client)
        data = self.phone("/api/phone/albums").get_json()
        self.assertEqual([(a["key"], a["count"]) for a in data["topics"]], [(str(made["id"]), 2)])
        got = self.phone(f"/api/phone/albums/photos?kind=topic&key={made['id']}").get_json()
        self.assertEqual([i["id"] for i in got["items"]], [self.y2026, self.y2015])


class KeptDownloadTest(AlbumTestCase):
    """서버에서 정리한 사진 목록의 대표(kept) 사진 정보와 기기 토큰 원본 내려받기."""

    def raw(self, pid, token=base.TOKEN):
        return self.client.get(f"/api/phone/photos/{pid}/raw", headers=self.auth(token))

    def test_kept_image_and_raw_download(self):
        phone_keeper = self.sent("K")
        self.trash(self.sent("on-phone"), phone_keeper)
        items = self.deleted_items()
        item = items["on-phone"]
        self.assertEqual((item["kept"], item["kept_asset_ids"]), (True, ["K"]))
        self.assertEqual(item["kept_photo_id"], phone_keeper)
        self.assertEqual(item["kept_kind"], "image")
        self.assertTrue(item["kept_filename"].endswith(".jpg"))
        self.assertGreater(item["kept_size"], 0)
        resp = self.raw(phone_keeper)
        try:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.mimetype, "image/jpeg")
            self.assertEqual(resp.data[:2], b"\xff\xd8")   # 원본 파일 그대로
        finally:
            resp.close()
        self.assertEqual(self.raw(phone_keeper, token=None).status_code, 401)
        self.assertEqual(self.raw(phone_keeper, token="wrong-token-0123456789").status_code, 401)

    def test_kept_gif_by_animation_and_extension(self):
        # 연속 사진 GIF 마법사 결과(is_animated=1)
        gif = self.sent("G")
        self.run_sql("UPDATE photos SET is_animated = 1, format = 'GIF' WHERE id = ?", (gif,))
        self.trash(self.sent("burst"), gif)
        # 확장자가 .gif 인 원본
        by_ext = self.add_photo("2026-12-19T10:00:00")
        conn = self.db()
        rel = conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ?", (by_ext,)).fetchone()[0]
        conn.close()
        new_rel = rel[:-4] + ".gif"
        (self.root / rel).rename(self.root / new_rel)
        self.run_sql("UPDATE photo_files SET rel_path = ?, file_name = ? WHERE photo_id = ?",
                     (new_rel, new_rel.rsplit("/", 1)[-1], by_ext))
        self.trash(self.sent("ext"), by_ext)
        items = self.deleted_items()
        self.assertEqual((items["burst"]["kept_photo_id"], items["burst"]["kept_kind"]), (gif, "gif"))
        self.assertEqual((items["ext"]["kept_photo_id"], items["ext"]["kept_kind"]), (by_ext, "gif"))
        self.assertTrue(items["ext"]["kept_filename"].endswith(".gif"))
        resp = self.raw(by_ext)
        try:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.mimetype, "image/gif")
        finally:
            resp.close()

    def test_mpo_still_image_is_not_gif(self):
        # iPhone 듀얼 카메라 JPEG(MPO)·RAW(ARW)은 is_animated=1 이어도 정지 사진 — GIF 로 잘못 내려오면 안 됩니다
        mpo = self.sent("M")
        self.run_sql("UPDATE photos SET is_animated = 1, format = 'MPO' WHERE id = ?", (mpo,))
        self.trash(self.sent("mpo-origin"), mpo)
        item = self.deleted_items()["mpo-origin"]
        self.assertEqual((item["kept_photo_id"], item["kept_kind"]), (mpo, "image"))

    def test_invisible_keeper_is_not_offered(self):
        sens = self.add_photo("2026-12-19T10:00:00")
        self.run_sql("INSERT INTO photo_flags (sha256, sensitive) VALUES (?, 1)", (self.sha_of(sens),))
        hid = self.add_photo("2026-12-19T10:00:00")
        self.run_sql("INSERT INTO photo_flags (sha256, hidden) VALUES (?, 1)", (self.sha_of(hid),))
        self.trash(self.sent("S"), sens)
        self.trash(self.sent("H"), hid)
        items = self.deleted_items()
        for asset in ("S", "H"):
            self.assertTrue(items[asset]["kept"])
            self.assertIsNone(items[asset]["kept_photo_id"])
            self.assertIsNone(items[asset]["kept_kind"])
            self.assertIsNone(items[asset]["kept_filename"])
            self.assertIsNone(items[asset]["kept_size"])
        self.assertEqual(self.raw(sens).status_code, 404)
        self.assertEqual(self.raw(hid).status_code, 404)

    def test_no_kept_media_fields_are_null(self):
        self.trash(self.sent("A"))
        item = self.deleted_items()["A"]
        self.assertFalse(item["kept"])
        self.assertIsNone(item["kept_photo_id"])
        self.assertIsNone(item["kept_kind"])

    def test_keeper_chain_resolves_final_photo(self):
        final = self.add_photo("2026-12-19T10:00:00")
        middle = self.add_photo("2026-12-19T09:00:00")
        self.trash(self.sent("A"), middle)   # A → middle
        self.trash(middle, final)             # middle → final (middle 도 나중에 정리됨)
        item = self.deleted_items()["A"]
        self.assertTrue(item["kept"])
        self.assertEqual(item["kept_photo_id"], final)
        self.assertEqual(item["kept_kind"], "image")
        resp = self.raw(final)
        try:
            self.assertEqual(resp.status_code, 200)
        finally:
            resp.close()


class PhonePhotoDetailDeleteTest(AlbumTestCase):
    """아이폰 앱 '속성 보기'(GET /api/phone/photos/<id>) · '삭제'(POST /api/phone/photos/<id>/delete).

    - 속성: 파일명·촬영일시·해상도·용량·경로·형식/GIF·태그·메모·좋아요 — 권한은 앨범 목록과 같은 비관리자 기준
    - 삭제: 영구 삭제가 아니라 서버 휴지통(.photo_trash) 이동 — 웹 삭제와 같은 pix.trash_files(reason='manual')
    """

    def detail(self, pid, token=base.TOKEN):
        return self.phone(f"/api/phone/photos/{pid}", token=token)

    def delete(self, pid, token=base.TOKEN):
        return self.client.post(f"/api/phone/photos/{pid}/delete", json={}, headers=self.auth(token))

    def test_detail_fields(self):
        pid = self.add_photo("2026-12-19T10:00:00")
        sha = self.sha_of(pid)
        self.run_sql("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '가족', 'user')", (sha,))
        self.run_sql("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '바다', 'ai')", (sha,))
        self.run_sql("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '선우', 'face')", (sha,))
        self.run_sql("INSERT INTO photo_flags (sha256, liked, note) VALUES (?, 1, '제주도 여행')", (sha,))
        resp = self.detail(pid)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        d = resp.get_json()
        self.assertEqual(d["id"], pid)
        self.assertEqual(d["filename"], "IMG_0001.jpg")
        self.assertEqual(d["taken_at"], "2026-12-19T10:00:00")
        self.assertEqual((d["width"], d["height"]), (320, 240))
        self.assertEqual(d["rel_path"], "Pictures/IMG_0001.jpg")
        self.assertEqual(d["size_bytes"], (self.root / d["rel_path"]).stat().st_size)
        self.assertEqual(d["media"], "SSD")
        self.assertEqual(d["format"], "JPEG")
        self.assertEqual(d["media_type"], "image")
        self.assertEqual(d["kind"], "image")
        self.assertFalse(d["is_gif"])
        self.assertTrue(d["liked"])
        self.assertEqual(d["note"], "제주도 여행")
        self.assertEqual(d["tags"], ["가족", "바다", "선우"])       # 사람 태그·AI 태그도 함께
        self.assertEqual(d["file_count"], 1)
        self.assertEqual([f["rel_path"] for f in d["files"]], ["Pictures/IMG_0001.jpg"])

    def test_detail_gif_video_and_mpo(self):
        gif = self.add_photo("2026-12-19T10:00:00")
        self.run_sql("UPDATE photos SET format = 'GIF', is_animated = 1 WHERE id = ?", (gif,))
        d = self.detail(gif).get_json()
        self.assertEqual((d["kind"], d["is_gif"]), ("gif", True))
        mpo = self.add_photo("2026-12-19T10:00:00")
        self.run_sql("UPDATE photos SET format = 'MPO', is_animated = 1 WHERE id = ?", (mpo,))
        d = self.detail(mpo).get_json()
        self.assertEqual((d["kind"], d["is_gif"]), ("image", False))
        video = self.add_photo("2026-12-19T10:00:00")
        self.run_sql("UPDATE photos SET media_type = 'video', format = 'MP4', duration = 12.5 WHERE id = ?", (video,))
        d = self.detail(video).get_json()
        self.assertEqual((d["kind"], d["is_gif"], d["media_type"]), ("video", False, "video"))
        self.assertEqual(d["duration"], 12.5)

    def test_album_photos_marks_gif(self):
        gif = self.add_photo("2026-12-19T10:00:00")
        plain = self.add_photo("2026-12-19T11:00:00")
        self.run_sql("UPDATE photos SET format = 'GIF', is_animated = 1 WHERE id = ?", (gif,))
        got = self.phone("/api/phone/albums/photos?kind=year&key=2026").get_json()
        flags = {i["id"]: (i["video"], i["gif"]) for i in got["items"]}
        self.assertEqual(flags, {gif: (False, True), plain: (False, False)})

    def test_detail_auth_visibility_and_missing_file(self):
        pid = self.add_photo("2026-12-19T10:00:00")
        self.assertEqual(self.detail(pid, token=None).status_code, 401)
        self.assertEqual(self.detail(pid, token="wrong-token-0123456789").status_code, 401)
        login.login_viewer(self.client)                       # 로그인 세션만으로는 기기 토큰 경로를 열 수 없음
        self.assertEqual(self.client.get(f"/api/phone/photos/{pid}").status_code, 401)
        login.logout(self.client)
        self.assertEqual(self.detail(999999).status_code, 404)
        for col in ("sensitive", "hidden"):
            hidden = self.add_photo("2026-12-19T10:00:00")
            self.run_sql(f"INSERT INTO photo_flags (sha256, {col}) VALUES (?, 1)", (self.sha_of(hidden),))
            self.assertEqual(self.detail(hidden).status_code, 404)
        gone = self.add_photo("2026-12-19T10:00:00")
        self.run_sql("UPDATE photo_files SET missing = 1 WHERE photo_id = ?", (gone,))
        self.assertEqual(self.detail(gone).status_code, 404)   # 살아 있는 파일이 없으면 없는 사진

    def test_delete_moves_to_server_trash(self):
        pid = self.add_photo("2026-12-19T10:00:00")
        before = self.phone("/api/phone/albums").get_json()
        self.assertEqual([(a["key"], a["count"]) for a in before["years"]], [("2026", 1)])
        resp = self.delete(pid)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        got = resp.get_json()
        self.assertTrue(got["success"])
        self.assertEqual((got["photo_id"], got["moved"]), (pid, 1))
        self.assertEqual(got["deleted_photo_ids"], [pid])
        self.assertTrue(got["batch"])
        # 파일은 지워지지 않고 .photo_trash/<batch>/ 안으로 옮겨져 되돌릴 수 있음
        moved = self.root / ".photo_trash" / got["batch"] / "Pictures/IMG_0001.jpg"
        self.assertTrue(moved.is_file())
        self.assertFalse((self.root / "Pictures/IMG_0001.jpg").exists())
        conn = self.db()
        try:
            row = conn.execute("SELECT reason, restored_at, purged_at, photo_id, sha256 FROM photo_trash").fetchone()
            self.assertEqual((row["reason"], row["restored_at"], row["purged_at"]), ("manual", None, None))
            self.assertEqual((row["photo_id"], row["sha256"]), (pid, self.sha_of(pid)))
            self.assertEqual(conn.execute("SELECT missing FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()[0], 1)
        finally:
            conn.close()
        self.assertEqual(self.detail(pid).status_code, 404)
        self.assertEqual(self.phone("/api/phone/albums/photos?kind=year&key=2026").get_json()["items"], [])
        after = self.phone("/api/phone/albums").get_json()   # 캐시를 바로 비워 줄어든 건수
        self.assertEqual(after["years"], [])
        again = self.delete(pid)                              # 두 번째 삭제는 이미 정리됨
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.get_json()["code"], "already_missing")

    def test_delete_auth_visibility_and_errors(self):
        pid = self.add_photo("2026-12-19T10:00:00")
        self.assertEqual(self.delete(pid, token=None).status_code, 401)
        self.assertEqual(self.delete(pid, token="wrong-token-0123456789").status_code, 401)
        login.login_viewer(self.client)
        self.assertEqual(self.client.post(f"/api/phone/photos/{pid}/delete", json={}).status_code, 401)
        login.logout(self.client)
        self.assertEqual(self.delete(999999).status_code, 404)
        hid = self.add_photo("2026-12-19T10:00:00")
        self.run_sql("INSERT INTO photo_flags (sha256, hidden) VALUES (?, 1)", (self.sha_of(hid),))
        self.assertEqual(self.delete(hid).status_code, 404)   # 숨김 사진은 지울 수 없음
        self.assertTrue((self.root / "Pictures/IMG_0002.jpg").is_file())
        (self.root / "Pictures/IMG_0001.jpg").unlink()        # 디스크에 파일이 없으면 409 · 옮긴 것 없음
        missing = self.delete(pid)
        self.assertEqual(missing.status_code, 409)
        self.assertEqual(missing.get_json()["code"], "file_not_found")
        self.assertEqual(self.phone(f"/api/phone/photos/{pid}").status_code, 200)   # DB 는 그대로 — 지운 것이 없음
        self.assertEqual(self.phone("/api/phone/albums/photos?kind=year&key=2026").get_json()["total"], 1)


class DateAlbumsTest(AlbumTestCase):
    """날짜 앨범 집계 — SQL GROUP BY 결과가 예전 행 루프와 한 글자도 다르지 않은지 경계 사례까지 확인."""

    def flag(self, pid, **cols):
        sets = ", ".join(f"{k} = excluded.{k}" for k in cols)
        self.run_sql(f"INSERT INTO photo_flags (sha256, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))}) "
                     f"ON CONFLICT(sha256) DO UPDATE SET {sets}", (self.sha_of(pid), *cols.values()))

    def tag(self, pid, tag):
        self.run_sql("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (self.sha_of(pid), tag))

    def albums_json(self, query=""):
        photo_albums._cache.clear()
        base.photos._data_stamp_cache.update(path=None, at=0.0, value=None)
        resp = self.client.get("/api/photos/albums" + query)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()

    def date_albums(self):
        conn = self.db()
        try:
            return photo_albums._date_albums(conn)
        finally:
            conn.close()

    def reference(self):
        """예전 구현(77,000행 파이썬 루프) 그대로 — 새 SQL 집계와 달라선 안 됩니다."""
        conn = self.db()
        try:
            rows = conn.execute(
                f"""SELECT substr(p.taken_at, 1, 7) AS month, p.id, COALESCE(fl.liked, 0) AS liked
                    FROM photos p LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
                    WHERE p.taken_at IS NOT NULL AND {base.photos._vis_join_clause('fl')} AND {base.photos.LIVE_FILE_SQL}
                    ORDER BY p.taken_at DESC, p.id DESC""").fetchall()
        finally:
            conn.close()
        years, months = {}, {}
        for r in rows:
            for albums, key in ((years, r["month"][:4]), (months, r["month"])):
                a = albums.setdefault(key, {"key": key, "title": key.replace("-", "."), "count": 0, "cover": r["id"], "liked": 0})
                a["count"] += 1
                if r["liked"] and not a["liked"]:
                    a.update(cover=r["id"], liked=1)
        return tuple([{k: v for k, v in a.items() if k != "liked"} for a in albums.values()] for albums in (years, months))

    def build(self):
        f = {}
        f["y2023"] = self.add_photo("2023-01-05T10:00:00")
        self.flag(f["y2023"], hidden=1)
        f["m05a"] = self.add_photo("2024-05-01T10:00:00")
        f["m05b"] = self.add_photo("2024-05-10T10:00:00")
        f["m05c"] = self.add_photo("2024-05-20T10:00:00")
        self.flag(f["m05c"], hidden=1)
        f["m06d"] = self.add_photo("2024-06-01T10:00:00")
        self.flag(f["m06d"], liked=1)
        f["m06e"] = self.add_photo("2024-06-15T10:00:00")
        f["m06f"] = self.add_photo("2024-06-15T10:00:00")
        self.flag(f["m06f"], liked=1)
        f["m06g"] = self.add_photo("2024-06-20T10:00:00")
        f["m07h"] = self.add_photo("2024-07-01T10:00:00")
        f["m07j"] = self.add_photo("2024-07-08T10:00:00")
        f["m07i"] = self.add_photo("2024-07-15T10:00:00")
        self.flag(f["m07i"], sensitive=1)
        f["m08"] = self.add_photo("2024-08-01T10:00:00")
        self.run_sql("UPDATE photo_files SET missing = 1 WHERE photo_id = ?", (f["m08"],))
        f["m01k"] = self.add_photo("2025-01-10T10:00:00")
        self.flag(f["m01k"], liked=1)
        f["m01l"] = self.add_photo("2025-01-12T10:00:00")
        f["m02a"] = self.add_photo("2025-02-03T10:00:00")
        f["m02b"] = self.add_photo("2025-02-04T10:00:00")
        f["y26m03"] = self.add_photo("2026-03-01T10:00:00")
        self.flag(f["y26m03"], liked=1)
        f["y26m04a"] = self.add_photo("2026-04-02T10:00:00")
        f["y26m04b"] = self.add_photo("2026-04-02T10:00:00")
        f["none"] = self.add_photo(None)
        return f

    def test_sql_matches_row_loop_and_covers(self):
        f = self.build()
        self.assertEqual(self.date_albums(), self.reference())
        months = self.date_albums()[1]
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in months], [
            ("2026-04", 2, f["y26m04b"]),   # 같은 촬영시각은 더 큰 id
            ("2026-03", 1, f["y26m03"]),
            ("2025-02", 2, f["m02b"]),
            ("2025-01", 2, f["m01k"]),       # 좋아요가 최근 촬영보다 우선
            ("2024-07", 2, f["m07j"]),       # 민감 사진 제외
            ("2024-06", 4, f["m06f"]),       # 좋아요 중 가장 최근 (같은 시각이면 더 큰 id)
            ("2024-05", 2, f["m05b"]),       # 숨김 사진 제외
        ])
        years = self.date_albums()[0]
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in years], [
            ("2026", 3, f["y26m03"]),   # 연도 표지는 그 해의 가장 최근 좋아요 사진 (최근 달 2026-04 에 없어도)
            ("2025", 4, f["m01k"]),
            ("2024", 8, f["m06f"]),
        ])

    def test_admin_show_hidden_and_sensitive(self):
        f = self.build()
        self.admin()
        data = self.albums_json("?show_hidden=1&show_sensitive=1")
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in data["months"]], [
            ("2026-04", 2, f["y26m04b"]),
            ("2026-03", 1, f["y26m03"]),
            ("2025-02", 2, f["m02b"]),
            ("2025-01", 2, f["m01k"]),
            ("2024-07", 3, f["m07i"]),
            ("2024-06", 4, f["m06f"]),
            ("2024-05", 3, f["m05c"]),
            ("2023-01", 1, f["y2023"]),
        ])
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in data["years"]], [
            ("2026", 3, f["y26m03"]), ("2025", 4, f["m01k"]), ("2024", 10, f["m06f"]), ("2023", 1, f["y2023"]),
        ])
        # 기본 보기(숨김·민감 제외)로 돌아오면 다시 빠집니다
        login.logout(self.client)
        login.login_viewer(self.client)
        data = self.albums_json()
        self.assertNotIn("2023-01", [a["key"] for a in data["months"]])
        self.assertEqual([(a["key"], a["count"]) for a in data["months"]][-1], ("2024-05", 2))

    def test_allowed_tags_restrict_date_albums(self):
        f = self.build()
        self.tag(f["m05a"], "선우")
        self.tag(f["m05b"], "선우")
        self.tag(f["m06f"], "가족")
        self.tag(f["m06g"], "선우")
        with base.dashboard_app.app.test_request_context("/api/photos/albums"), \
                mock.patch.dict(base.photos._auth, {"allowed_tags": lambda: ["선우"]}):
            conn = self.db()
            try:
                got = photo_albums._date_albums(conn)
                ref = self.reference()
            finally:
                conn.close()
        self.assertEqual(got, ref)
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in got[1]],
                         [("2024-06", 1, f["m06g"]), ("2024-05", 2, f["m05b"])])
        self.assertEqual([(a["key"], a["count"], a["cover"]) for a in got[0]], [("2024", 3, f["m06g"])])


del AlbumTestCase

if __name__ == "__main__":
    unittest.main()
