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
| `state\status.json` | `ok` / `needs_login` / `ready` / `starting` |
| `logs\keeper.log` | Log xoay 5MB × 3 |

## Bắt đầu (một lần)

```powershell
cd C:\Users\Admin\Desktop\Code\findmy-browser
python keeper.py setup
```

Cửa sổ Chrome mở ra → **bạn tự đăng nhập iCloud** → tick **"Trust this browser"**:
- Máy có Windows Hello: "Sign in with a passkey".
- Máy **không có** Windows Hello: nhập Apple ID + mật khẩu thật + mã 2FA từ
  iPhone (app-specific password không dùng được cho web sign-in — phải là
  mật khẩu chính). Script chỉ chờ và xác nhận phiên sống — nó không bao giờ
  xin hay lưu mật khẩu.

### Đăng nhập từ xa (không cần ngồi trước máy này)

```powershell
python keeper.py login-door --tunnel
```

Mở một "login door": Chrome trên máy này hiển thị qua luồng ảnh tới trình
duyệt của bạn (điện thoại/laptop, qua Cloudflare quick tunnel), bạn click/gõ
bình thường để nhập mật khẩu + mã 2FA, tick "Trust this browser". Door tự
đóng ngay khi phiên sống (tối đa 20 phút mặc định). Link chứa token ngẫu
nhiên — chỉ chia sẻ cho chính bạn, ai có link đều điều khiển được Chrome
trong khi door mở. Sau khi door đóng, chạy `keeper.py run` để poll.

Điều kiện: cần `cloudflared` trên PATH cho `--tunnel`
(`winget install --id Cloudflare.cloudflared -e`); bỏ `--tunnel` nếu chỉ
dùng trong mạng LAN qua `http://127.0.0.1:8765` trên chính máy này.
Sau khi trust: các lần đăng nhập lại chỉ cần mật khẩu (browser tin cậy bỏ
qua bước mã 2FA) — vẫn qua door được.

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