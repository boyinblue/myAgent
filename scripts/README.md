# Runtime scripts

- `linux/`: Bash entry points for bot startup, auto-restart, and daily digest.
- `linux/disk-power/`: SSD·MyPassport 마운트와 HDD 대기(standby) 전환 스크립트.
- `linux/iphone-usb-sync/`: 아이폰을 USB로 꽂으면 새 사진·동영상을 SSD로 자동 복사하는 스크립트 + udev/systemd 설치 세트 (`README.md` 참고).
- Windows PowerShell entry points remain at their current paths for scheduled-task compatibility.

The root-level autostart scripts are intentionally retained to avoid breaking existing services.
