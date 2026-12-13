# FindMy Browser Keeper

Trình giữ phiên iCloud "browser thường trú" đọc vị trí Find My trên máy PC này,
theo thiết kế trong [PLAN.md](PLAN.md). Chưa tích hợp PWA — state ghi local.

## Cách hoạt động (tóm tắt)

Chrome THẬT giữ profile tin cậy tại `%LOCALAPPDATA%\FindMyBrowser\profile`.
Keeper attach qua CDP, mỗi 15 phút gọi FMIP từ trong trang
`icloud.com/find` (cookie tự đi kèm — dấu vết giống người thật), ghi:

| File | Nội dung |
|---|---|
| `state\location.json` | Vị trí + pin + timestamp gốc Apple của từng thiết bị |
| `state\history.jsonl` | Lịch sử điểm (xoay 30 ngày) |
| `state\status.json` | `ok` / `quiet` / `needs_login` / `ready` |
| `logs\keeper.log` | Log xoay 5MB × 3 |

## Bắt đầu (một lần)

```powershell
cd C:\Users\Admin\Desktop\Code\findmy-browser
python keeper.py setup
```

Cửa sổ Chrome mở ra → **bạn tự đăng nhập iCloud bằng passkey (Windows Hello)**
→ tick **"Trust this browser"**. Script chỉ chờ và xác nhận phiên sống —
nó không bao giờ xin hay lưu mật khẩu.

## Chạy hằng ngày

```powershell
python keeper.py run        # daemon headless (poll mỗi 15')
python keeper.py status     # xem trạng thái + vị trí mới nhất
```

Tự khởi động cùng Windows (tuỳ chọn, sau khi đã nghiệm thu):

```powershell
pwsh -File taskschd_install.ps1
```

Khi `status` báo `needs_login` (session hết hạn, trần ~90 ngày của Apple):

```powershell
python keeper.py renew      # mở cửa sổ, chạm Windows Hello một lần
```

Daemon KHÔNG tự đăng nhập lại và không crash-loop khi hết phiên — nó chờ
kiểm tra lại mỗi 5 phút và toast Windows báo để bạn chạy `renew`.

## Phase 0 — xác thực giả định (làm sau khi đăng nhập được)

```powershell
python probe_traffic.py --minutes 30
```

Bắt toàn bộ traffic FMIP của trang Find → tự discovery `endpoint` +
`clientBuildNumber` thật → ghi `state\fmip_override.json` để keeper replay
đúng tham số trang thật dùng. Nếu chưa chạy probe, keeper dùng default
(theo pyicloud/MiscUtilities) — vẫn hoạt động nhưng chưa xác chứng.

## Cấu hình

- `devices.json` (copy từ `devices.example.json`): nhãn thiết bị + chuỗi con
  khớp id/tên để ghi vào history.
- `state\fmip_override.json`: ghi đè `endpoint`, `client_build_number`,
  `poll_seconds`, `quiet_start`, `quiet_end` (do probe ghi, hoặc tự sửa).

## An toàn (bất biến — xem PLAN.md)

- Không mật khẩu Apple ID ở bất kỳ file/secret nào; chỉ web session trong
  profile (mã hoá DPAPI theo tài khoản Windows).
- State ngoài repo, ngoài đường sync; `.gitignore` chặn `state/`, `devices.json`.
- Một tiến trình giữ session (lock file); CDP port 9333 chỉ bind loopback.