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


del AlbumTestCase

if __name__ == "__main__":
    unittest.main()
