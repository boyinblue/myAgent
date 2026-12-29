#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""디스크 매체 종류(HDD / SSD / NVMe / SD 카드) 자동 감지 · API · UI 회귀 테스트

- tools/disks.py: 파티션 경로에서 부모 디스크를 찾아 mmcblk*→SD, nvme*→NVMe,
  나머지는 /sys/block/<disk>/queue/rotational (0=SSD, 1=HDD). 확인할 수 없으면 None (추측 금지).
- office._usage·_backup_usage: media_type·media_label 포함, MyPassport(2차 백업) 등 기존 필드 유지.
- GET /api/office·/api/disks/browse 응답에 media_type·media_label 포함.
- office.js renderStorage · backup.js renderBrowse 가 매체 배지를 렌더(없으면 생략).

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import disks  # noqa: E402
import office  # noqa: E402


def make_sys_block(base, rotational, removable=None):
    """base/sys/block/<disk>/queue/rotational(+ removable) 파일을 만들고 그 경로를 돌려줍니다."""
    block = Path(base) / "sys" / "block"
    for disk, value in rotational.items():
        queue = block / disk / "queue"
        queue.mkdir(parents=True, exist_ok=True)
        (queue / "rotational").write_text(str(value) + "\n", encoding="utf-8")
    for disk, value in (removable or {}).items():
        folder = block / disk
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "removable").write_text(str(value) + "\n", encoding="utf-8")
    if not block.exists():
        block.mkdir(parents=True, exist_ok=True)
    return block


class DiskMediaTypeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sys_block = make_sys_block(self.tmp.name, {
            "sda": 0, "sdb": 1, "sdc": 0, "sdd": 1, "vda": 0, "xvdb": 1, "sdf": 2,
        }, removable={"sda": 0, "sdb": 0, "sdd": 1})

    def test_partition_names_map_to_parent_disk(self):
        self.assertEqual(disks._block_disk_name("/dev/mmcblk0p2"), "mmcblk0")
        self.assertEqual(disks._block_disk_name("/dev/mmcblk0"), "mmcblk0")
        self.assertEqual(disks._block_disk_name("/dev/nvme0n1p1"), "nvme0n1")
        self.assertEqual(disks._block_disk_name("/dev/nvme0n1"), "nvme0n1")
        self.assertEqual(disks._block_disk_name("/dev/sda1"), "sda")
        self.assertEqual(disks._block_disk_name("sdb12"), "sdb")
        self.assertEqual(disks._block_disk_name("/dev/vda1"), "vda")
        self.assertEqual(disks._block_disk_name("/dev/xvdb2"), "xvdb")
        for skip in ("/dev/loop0", "/dev/dm-0", "/dev/sr0", "/dev/zram0", "/dev/md0", "/dev/nbd0", ""):
            self.assertIsNone(disks._block_disk_name(skip), skip)

    def test_mmcblk_is_sd_card(self):
        for device in ("/dev/mmcblk0p2", "/dev/mmcblk0", "mmcblk0p1"):
            self.assertEqual(disks.media_info(device, self.sys_block),
                             {"media_type": "SD", "media_label": "SD 카드"}, device)

    def test_nvme_is_nvme_ssd(self):
        for device in ("/dev/nvme0n1p1", "/dev/nvme0n1", "nvme1n1p2"):
            self.assertEqual(disks.media_info(device, self.sys_block),
                             {"media_type": "NVMe", "media_label": "NVMe SSD"}, device)

    def test_sata_scsi_rotational_0_is_ssd_and_1_is_hdd(self):
        self.assertEqual(disks.media_info("/dev/sda1", self.sys_block),
                         {"media_type": "SSD", "media_label": "SSD"})
        self.assertEqual(disks.media_info("/dev/sdb1", self.sys_block),
                         {"media_type": "HDD", "media_label": "HDD"})
        self.assertEqual(disks.media_info("/dev/vda1", self.sys_block)["media_type"], "SSD")
        self.assertEqual(disks.media_info("/dev/xvdb1", self.sys_block)["media_type"], "HDD")

    def test_usb_card_reader_with_rotational_1_is_sd_card(self):
        # microSD USB 카드리더기: sd* + ROTA=1 이어도 /sys/block/sdd/removable=1 이면 SD 카드
        self.assertEqual(disks.media_info("/dev/sdd1", self.sys_block),
                         {"media_type": "SD", "media_label": "SD 카드"})
        # USB 외장 HDD(MyPassport): ROTA=1, removable=0 → HDD 그대로 (영향 없음)
        self.assertEqual(disks.media_info("/dev/sdb1", self.sys_block),
                         {"media_type": "HDD", "media_label": "HDD"})
        # 내장 SSD: ROTA=0, removable=0 → SSD 그대로
        self.assertEqual(disks.media_info("/dev/sda1", self.sys_block),
                         {"media_type": "SSD", "media_label": "SSD"})

    def test_usb_bridge_or_unknown_fails_safe_to_none(self):
        # /sys/block/<disk>/queue/rotational 이 없거나 값이 이상하면 표시하지 않습니다 (추측 금지)
        self.assertEqual(disks.media_info("/dev/sdz1", self.sys_block),
                         {"media_type": None, "media_label": None})
        self.assertEqual(disks.media_info("/dev/sdf1", self.sys_block),   # rotational=2 (알 수 없는 값)
                         {"media_type": None, "media_label": None})
        self.assertEqual(disks.media_info("/dev/weird1", self.sys_block),
                         {"media_type": None, "media_label": None})
        self.assertEqual(disks.media_info("/dev/loop0", self.sys_block),
                         {"media_type": None, "media_label": None})
        # sysfs 자체가 없는 환경(개발 PC·윈도우)과 네트워크 소스
        for device in ("/dev/sda1", "server:/share", "//nas/share", None, "", "unknown"):
            info = disks.media_info(device, Path(self.tmp.name) / "no-sys-block")
            self.assertEqual(info, {"media_type": None, "media_label": None}, device)

    def test_device_for_resolves_mount_source_and_by_uuid(self):
        mount = {"source": "/dev/sdb1"}
        self.assertEqual(disks.device_for({"fs_uuid": ""}, mount), "/dev/sdb1")
        self.assertIsNone(disks.device_for({}, {"source": "server:/share"}))
        # by-uuid 심볼릭 링크 → 실제 디바이스
        dev = Path(self.tmp.name) / "dev"
        (dev / "disk" / "by-uuid").mkdir(parents=True)
        (dev / "nvme0n1p1").touch()
        (dev / "disk" / "by-uuid" / "UUID-1").symlink_to(dev / "nvme0n1p1")
        got = disks.device_for({"fs_uuid": "UUID-1"}, None, by_uuid=dev / "disk" / "by-uuid")
        self.assertEqual(got, os.path.realpath(str(dev / "nvme0n1p1")))
        self.assertIsNone(disks.device_for({"fs_uuid": "MISSING"}, None, by_uuid=dev / "disk" / "by-uuid"))


class OfficeStorageMediaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sys_block = make_sys_block(self.tmp.name, {"sda": 0, "sdb": 1})
        p = mock.patch.object(disks, "SYS_BLOCK", str(self.sys_block))
        p.start()
        self.addCleanup(p.stop)

    def test_data_disk_gets_media_fields(self):
        m = {"name": "SSD", "path": "/mnt/ssd", "fs_uuid": "u-1"}
        with mock.patch.object(office.pix, "check_medium", return_value=(True, "", {})), \
             mock.patch.object(office.disks, "state", return_value=("on", {"auto": False, "source": "/dev/sda1"})), \
             mock.patch.object(office.disks, "usb_link", return_value=None), \
             mock.patch.object(office.disks, "usage", return_value={"total": 100, "used": 10, "free": 90}):
            info = office._usage(m, 0)
        self.assertEqual((info["media_type"], info["media_label"]), ("SSD", "SSD"))
        self.assertEqual((info["role"], info["connected"], info["free"]), ("data", True, 90))

        # mmcblk SD 카드는 sysfs 없이도 판별됩니다
        with mock.patch.object(office.pix, "check_medium", return_value=(True, "", {})), \
             mock.patch.object(office.disks, "state", return_value=("on", {"auto": False, "source": "/dev/mmcblk0p2"})), \
             mock.patch.object(office.disks, "usb_link", return_value=None), \
             mock.patch.object(office.disks, "usage", return_value={"total": 10, "used": 1, "free": 9}):
            sd = office._usage({"name": "SD카드", "path": "/mnt/sd"}, 1)
        self.assertEqual((sd["media_type"], sd["media_label"]), ("SD", "SD 카드"))

    def test_mypassport_backup_keeps_fields_and_shows_hdd(self):
        b = {"label": "MyPassport", "path": "/mnt/mypassport", "fs_uuid": "cccc-3"}
        with mock.patch.object(office.disks, "state", return_value=("on", {"auto": True, "source": "/dev/sdb1"})), \
             mock.patch.object(office.disks, "usb_link", return_value={"version": "3.0", "mbps": 5000}), \
             mock.patch.object(office.disks, "usage", return_value={"total": 2000, "used": 500, "free": 1500}):
            info = office._backup_usage(b, "MyPassport")
        self.assertEqual((info["name"], info["label"], info["role"]), ("MyPassport", "MyPassport", "backup"))
        self.assertEqual((info["state"], info["connected"], info["auto"]), ("on", True, True))
        self.assertEqual(info["usb"], {"version": "3.0", "mbps": 5000})
        self.assertEqual((info["media_type"], info["media_label"]), ("HDD", "HDD"))

    def test_unconfigured_or_absent_disk_has_media_fields_none(self):
        info = office._backup_usage({"path": "", "fs_uuid": ""}, "Backup")
        self.assertEqual((info["media_type"], info["media_label"]), (None, None))
        with mock.patch.object(office.disks, "state", return_value=("absent", {"auto": True})), \
             mock.patch.object(office.disks, "usb_link", return_value=None):
            info = office._backup_usage({"path": "/mnt/x", "fs_uuid": "gone"}, "Backup")
        self.assertEqual((info["state"], info["media_type"], info["media_label"]), ("absent", None, None))

    def test_api_office_includes_media_fields(self):
        self.addCleanup(lambda: office._cache.update({"at": 0.0, "data": None}))
        info = {"name": "SSD", "label": "Data", "role": "data", "connected": True, "state": "on",
                "auto": False, "total": 100, "used": 10, "free": 90, "usb": None,
                "media_type": "SD", "media_label": "SD 카드"}
        unknown = {"name": "USB", "label": "USB STICK", "role": "data", "connected": True, "state": "on",
                   "auto": False, "total": 10, "used": 1, "free": 9, "usb": None,
                   "media_type": None, "media_label": None}
        fresh = {"staff": [], "storage": [info, unknown], "handoffs": [], "uploads": {}}
        office._cache.update({"at": 0.0, "data": None})
        client = dashboard_app.app.test_client()
        login_viewer(client)
        with mock.patch.object(office, "_collect", return_value=fresh):
            resp = client.get("/api/office", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        storage = resp.get_json()["storage"]
        self.assertEqual((storage[0]["media_type"], storage[0]["media_label"]), ("SD", "SD 카드"))
        # 매체를 모르는 디스크도 두 필드는 항상 들어 있고 None 입니다
        self.assertIn("media_type", storage[1])
        self.assertIn("media_label", storage[1])
        self.assertEqual((storage[1]["media_type"], storage[1]["media_label"]), (None, None))


class DisksBrowseMediaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "mnt"
        self.root.mkdir()
        self.sys_block = make_sys_block(base, {"sda": 0, "sdb": 1})
        self.mountinfo = base / "mountinfo"
        self.lsblk = {}
        lines, dev_index = [], 0
        mounts = [
            ("ssd", "ext4", "/dev/sda1", "SSD Data"),
            ("hdd", "ext4", "/dev/sdb1", "MyPassport"),
            ("sd", "vfat", "/dev/mmcblk0p2", "SDCARD"),
            ("nvme", "ext4", "/dev/nvme0n1p1", "NVMe Data"),
            ("unknown", "ext4", "/dev/sdz1", "USB STICK"),
        ]
        for folder, fstype, device, label in mounts:
            path = self.root / folder
            path.mkdir()
            dev_index += 1
            lines.append(f"{dev_index} 1 8:{dev_index} / {path} rw,relatime shared:1 - {fstype} {device} rw")
            self.lsblk[str(path)] = {"label": label, "uuid": f"UUID-{folder}", "fstype": fstype,
                                     "size": 1000, "device": device}
        (self.root / "unmounted").mkdir()
        self.mountinfo.write_text("\n".join(lines) + "\n", encoding="utf-8")
        environ = mock.patch.dict(os.environ, {disks.DISK_BROWSE_ROOT_ENV: str(self.root)})
        environ.start()
        self.addCleanup(environ.stop)
        for target, attr, value in ((disks, "MOUNTINFO_PATH", self.mountinfo),
                                    (disks, "SYS_BLOCK", str(self.sys_block)),
                                    (disks, "lsblk_table", lambda: self.lsblk),
                                    (disks, "_dev_link_map", lambda kind: {})):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def test_browse_dir_entries_include_media_type_and_label(self):
        data = disks.browse_dir("", root=self.root, mountinfo=self.mountinfo, lsblk=self.lsblk)
        by_name = {e["name"]: e for e in data["entries"]}
        expected = {
            "ssd": ("SSD", "SSD"),
            "hdd": ("HDD", "HDD"),
            "sd": ("SD", "SD 카드"),
            "nvme": ("NVMe", "NVMe SSD"),
            "unknown": (None, None),
        }
        for name, pair in expected.items():
            self.assertEqual((by_name[name]["media_type"], by_name[name]["media_label"]), pair, name)
        self.assertEqual((by_name["unmounted"]["media_type"], by_name["unmounted"]["media_label"]),
                         (None, None))
        # 어느 항목이든 두 필드는 항상 들어 있습니다
        for entry in data["entries"]:
            self.assertIn("media_type", entry)
            self.assertIn("media_label", entry)

    def test_api_disks_browse_returns_media_fields(self):
        client = dashboard_app.app.test_client()
        login_viewer(client)
        with client.session_transaction() as sess:
            sess["admin_authenticated"] = True
        resp = client.get("/api/disks/browse", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        by_name = {e["name"]: e for e in resp.get_json()["entries"]}
        self.assertEqual((by_name["sd"]["media_type"], by_name["sd"]["media_label"]), ("SD", "SD 카드"))
        self.assertEqual((by_name["nvme"]["media_type"], by_name["nvme"]["media_label"]), ("NVMe", "NVMe SSD"))
        self.assertEqual((by_name["ssd"]["media_type"], by_name["ssd"]["media_label"]), ("SSD", "SSD"))
        self.assertEqual((by_name["hdd"]["media_type"], by_name["hdd"]["media_label"]), ("HDD", "HDD"))
        self.assertEqual((by_name["unknown"]["media_type"], by_name["unknown"]["media_label"]), (None, None))
        # 마운트된 폴더 안으로 들어가면 current 에도 매체 정보가 있습니다
        resp = client.get("/api/disks/browse?path=sd", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        current = resp.get_json()["current"]
        self.assertEqual((current["media_type"], current["media_label"]), ("SD", "SD 카드"))


class DiskMediaUiTest(unittest.TestCase):
    """office.js renderStorage 와 backup.js renderBrowse 가 매체 배지를 실제로 렌더하는지 quickjs 로 확인."""

    @staticmethod
    def _extract(js, start_marker, end_marker):
        start = js.index(start_marker)
        end = js.index(end_marker, start)
        return js[start:end]

    def test_dashboard_css_has_media_badge_and_wraps_on_mobile(self):
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        for token in (".disk-media-badge", ".disk-media-badge.sd", ".disk-media-badge.nvme",
                      ".disk-media-badge.ssd", ".disk-media-badge.hdd", "white-space: nowrap",
                      ".storage-line { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap;"):
            self.assertIn(token, html)
        badge_rule = re.search(r"\.disk-media-badge \{[^}]*\}", html).group(0)
        for prop in ("display: inline-block", "font-size: 10px", "padding: 1px 6px", "white-space: nowrap"):
            self.assertIn(prop, badge_rule)

    def test_office_render_storage_shows_badges_and_keeps_mypassport(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        self.assertIn("media_type", js)
        self.assertIn("diskMediaBadge", js)
        badge_fn = self._extract(js, "function diskMediaBadge(kind, label) {", "\nfunction diskButtons")
        render_fn = self._extract(js, "function renderStorage(storage) {", "\nasync function callStaff")
        # extract 가 renderStorage 끝의 닫는 중괄호까지 포함하도록 다음 함수 직전의 공백을 정리합니다
        render_fn = render_fn.rstrip()
        self.assertTrue(render_fn.endswith("}"), render_fn[-80:])
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        ctx = quickjs.Context()
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const DISK_STATES = { on: '켜짐', standby: '꺼짐 · 쓰면 켜짐', off: '분리됨', absent: '꽂혀 있지 않음', unset: '준비 안 됨' };
const DETACH_ACTIVE_STATES = new Set(['draining', 'unmounting']);
const gb = (n) => (n >= 1e12 ? `${(n / 1e12).toFixed(2)}TB` : `${(n / 1e9).toFixed(1)}GB`);
let lastStorage = [];
let lastUploads = null;
let storageList = { innerHTML: '', insertAdjacentHTML(pos, html) { this.innerHTML += html; } };
function diskButtons() { return ''; }
function uploadsRow() { return ''; }
function diskDetachOf(s) { const d = s && s.detach; return d && typeof d === 'object' ? d : null; }
function diskDetachActive(s) { const d = diskDetachOf(s); return Boolean(d && DETACH_ACTIVE_STATES.has(d.state)); }
function detachBlockerText(d) { const b = Array.isArray(d && d.blockers) ? d.blockers.filter(Boolean) : []; return b.length ? `${b.join(', ')} 끝나는 중` : '진행 중인 작업 끝나는 중'; }
function detachActiveText(d) { if (!d) return ''; const base = d.state === 'unmounting' ? '분리 준비 중 · 마운트 해제 중' : `분리 준비 중 · ${detachBlockerText(d)}`; const sec = d.remaining_seconds != null ? ` (${Math.max(0, Number(d.remaining_seconds) || 0)}초 남음)` : ''; return base + sec; }
"""
        ctx.eval(prelude + "\n" + badge_fn + "\n" + render_fn + """
renderStorage([
  { name: 'SSD', label: 'Data', role: 'data', connected: true, state: 'on', auto: false, total: 500, used: 100, free: 400, usb: null, media_type: 'SSD', media_label: 'SSD' },
  { name: 'MyPassport', label: 'MyPassport', role: 'backup', configured: true, connected: true, state: 'on', auto: true, total: 2000, used: 500, free: 1500, usb: { version: '3.0', mbps: 5000 }, media_type: 'HDD', media_label: 'HDD' },
  { name: 'SDCARD', label: 'SD카드', role: 'backup', configured: true, connected: true, state: 'standby', auto: true, total: null, used: null, free: null, usb: null, media_type: 'SD', media_label: 'SD 카드' },
  { name: 'NVMe', label: 'NVMe Data', role: 'data', connected: true, state: 'on', auto: false, total: 1000, used: 1, free: 999, usb: null, media_type: 'NVMe', media_label: 'NVMe SSD' },
  { name: 'USB', label: 'USB STICK', role: 'data', connected: true, state: 'on', auto: false, total: 10, used: 1, free: 9, usb: null, media_type: null, media_label: null },
  { name: 'Backup', label: 'Backup', role: 'backup', configured: false, state: 'unset', auto: false, connected: false, total: null, used: null, free: null, media_type: null, media_label: null }
]);
JSON.stringify({ html: storageList.innerHTML });
""")
        out = ctx.eval("JSON.stringify({ html: storageList.innerHTML })")
        html = __import__("json").loads(out)["html"]
        self.assertEqual(html.count('class="disk-media-badge '), 4)
        self.assertIn('class="disk-media-badge ssd"', html)
        self.assertIn('class="disk-media-badge hdd"', html)
        self.assertIn('class="disk-media-badge sd" title="SD 카드"', html)
        self.assertIn('class="disk-media-badge nvme" title="NVMe SSD"', html)
        # 기존 표시(MyPassport · USB 연결 속도)는 그대로 남습니다
        self.assertIn("MyPassport", html)
        self.assertIn("USB 3.0", html)
        self.assertIn('title="현재 연결 속도 5Gbps"', html)
        # 배지를 모르는 USB STICK 줄에는 배지가 없습니다
        usb_line = next(chunk for chunk in html.split("<li>") if "USB STICK" in chunk)
        self.assertNotIn("disk-media-badge", usb_line)

    def test_backup_render_browse_shows_media_badges(self):
        js = (WEB_DASHBOARD_DIR / "static" / "backup.js").read_text(encoding="utf-8")
        self.assertIn("media_type", js)
        self.assertIn("media_label", js)
        badge_fn = self._extract(js, "  const diskMediaBadge = (kind, label) => {", "\n  async function loadBrowse")
        badge_fn = badge_fn[:badge_fn.index("\n  };") + len("\n  };")]
        render_fn = self._extract(js, "  function renderBrowse() {", "\n  function selectBrowseEntry")
        render_fn = render_fn.rstrip()
        self.assertTrue(render_fn.endswith("}"), render_fn[-80:])
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        ctx = quickjs.Context()
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const formatBytes = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)}GB` : `${n}KB`);
const els = {
  backupDiskBrowsePath: { textContent: '' },
  backupDiskBrowseUp: { disabled: false },
  backupDiskBrowseList: { innerHTML: '' },
};
const $ = (id) => els[id] || null;
let browseNoteText = '';
function browseNote(text) { browseNoteText = text; }
const browse = { data: null };
"""
        ctx.eval(prelude + "\n" + badge_fn + "\n" + render_fn + """
browse.data = {
  path: '/mnt', parent: null,
  entries: [
    { name: 'photodisk', path: '/mnt/photodisk', is_dir: true, mounted: true, label: 'SDCARD', fstype: 'vfat', size_bytes: 1000000000, free_bytes: 500000000, fs_uuid: 'U1', media_type: 'SD', media_label: 'SD 카드' },
    { name: 'mypassport', path: '/mnt/mypassport', is_dir: true, mounted: true, label: 'MyPassport', fstype: 'ext4', size_bytes: 2000000000, free_bytes: 1000000000, fs_uuid: null, media_type: 'HDD', media_label: 'HDD' },
    { name: 'plain', path: '/mnt/plain', is_dir: true, mounted: false, label: null, fstype: null, size_bytes: null, free_bytes: null, fs_uuid: null, media_type: null, media_label: null },
  ],
};
renderBrowse();
""")
        html = __import__("json").loads(ctx.eval("JSON.stringify(els.backupDiskBrowseList.innerHTML)"))
        self.assertEqual(html.count('class="disk-media-badge '), 2)
        self.assertIn('class="disk-media-badge sd" title="SD 카드"', html)
        self.assertIn('class="disk-media-badge hdd" title="HDD"', html)
        self.assertIn("MyPassport", html)
        self.assertIn("라벨 SDCARD", html)
        # 매체를 모르는 항목과 마운트 안 된 폴더에는 배지가 없습니다
        plain_line = next(chunk for chunk in html.split("<li>") if "plain" in chunk)
        self.assertNotIn("disk-media-badge", plain_line)


if __name__ == "__main__":
    unittest.main()
