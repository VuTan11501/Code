# FindMy Browser Keeper — Implementation Plan

Mục tiêu: duy trì một phiên đăng nhập iCloud **bền** trên máy PC này, đủ để đọc vị
trí Find My (FMIP) theo lịch mà **không lưu mật khẩu Apple ID ở bất kỳ đâu và
không nhập mã 2FA khi gia hạn**.

Hai tiêu chí nghiệm thu cấp độ dự án (từ 2026-12-13):

1. Apple không revoke session (kỷ luật dấu chân "người thật").
2. Không phải đăng nhập lại nhiều — kỳ vọng thực tế tối đa: ~90 ngày/lần. Trần
   90 ngày do Apple đặt, không thể phá. Máy này **không có Windows Hello**
   (xác nhận 2026-12-14) nên passkey không dùng được ở đây; đường gia hạn chuẩn
   là mật khẩu thật qua login-door (browser đã trust → không cần mã 2FA).

State/data **chỉ ở local** giai đoạn này (chưa đụng PWA/Gist).

---

## Kiến trúc chốt (v2 — sau review)

```
┌─ keeper.py ── Task Scheduler (khi logon) ────────────────────────────────┐
│  1. spawn chrome.exe (Chrome THẬT, flags tối thiểu, không --enable-       │
│     automation) với --user-data-dir=...\profile --remote-debugging-port   │
│  2. attach qua CDP (Playwright connect_over_cdp)                          │
│  3. tab thường trú icloud.com/find; mỗi 15' fetch chủ động trong page     │
│     context: refreshClient + locate → ghi state\location.json             │
│  4. health probe + status.json; quiet hours 23:00–06:59                   │
│  5. hết session: status NEEDS_LOGIN, KHÔNG tự login, KHÔNG tự mở headed   │
└───────────────────────────────────────────────────────────────────────────┘
```

Bất biến an toàn (cấm vi phạm):

- Script **không bao giờ** tự mở cửa sổ headed (kể cả lúc hết session) — headed
  chỉ mở khi người dùng tự chạy `setup`/`renew` bằng tay. Task Scheduler không
  được phép bật cửa sổ giữa đêm.
- Không lưu mật khẩu Apple ID ở bất kỳ đâu. Không app-specific password
  (FMIP không cho dùng — chỉ web session tin cậy).
- Trạng thái `NEEDS_LOGIN` thì tiến trình đứng yên chờ người; Task Scheduler
  không respawn.
- Toàn bộ state (profile, cookie) ở `%LOCALAPPDATA%\FindMyBrowser\` — ngoài
  repo, ngoài đường sync (OneDrive). Cấm để trong repo; `.gitignore` chặn.
- Profile Chrome automation tách khỏi Chrome cá nhân (không sync, không lẫn
  profile).
- Một tiến trình duy nhất giữ session (lock file chống double-launch).

---

## Trạng thái triển khai

- **2026-12-14 — Survival experiment XONG: gắn CDP liên tục giết phiên FMIP.**
  Login lần 1+2: phiên chết sau ~90s khi Playwright attach liên tục (dù không
  gửi request tự chế nào). Đối chứng không-attach (`probe_survival.py`):
  phiên sống trọn 6 phút, `refreshClient` 200 khi attach đúng 1 lần ở cuối.
  → Daemon **không được attach thường trú**; mô hình ứng viên: attach ngắn
  vài giây mỗi nhịp poll rồi ngắt (`probe_brief_attach.py` — CHƯA có kết quả,
  2 lần chạy đều hụt nhịp login của người dùng, chờ chạy lại khi có người trực).
  Detector theo iframe: iframe đăng nhập **luôn nằm trong DOM** (ẩn khi đã
  login) — chỉ có visibility/refreshClient-200 mới là tín hiệu thật.
  Cookie trust `X_APPLE_WEB_KB-*` được cấp thành công từ lần login đầu
  confirmed qua Cookies DB (persistent, hết hạn ~02/2027).
- **2026-12-16 — Brief-attach SURVIVES (6/6 chu kỳ 200 trong 258s).**
  Daemon chốt mô hình: Chrome headless thường trú **detached**, mỗi nhịp
  (300s) attach vài giây gọi `refreshClient` rồi ngắt ngay — nhịp này vừa
  là keepalive FMIP (idle-expiry 8–17 phút) kể cả qua đêm (bỏ quiet-hours
  skip ở daemon). `cmd_run` đã tái cấu trúc theo mô hình này.
- **2026-12-14 — Login door + đường mật khẩu (máy không có Windows Hello)**:
  `keeper.py login-door [--tunnel]` — driver từ xa qua screenshot/input
  forwarding (CDP), tự đóng khi phiên sống; người dùng gõ mật khẩu thật +
  mã 2FA (passkey không dùng được khi máy không có Windows Hello — xác nhận
  2026-12-14). Cloudflare quick tunnel qua `cloudflared` phơi door ra
  internet với token capability-URL. Sau trust, gia hạn chỉ cần mật khẩu.
- **2026-12-13 — Phase 1 skeleton đã commit** (trừ thao tác đăng nhập passkey
  do người dùng tự làm sau): `keeper.py` (setup/run/renew/status),
  `probe_traffic.py` (Phase 0a), `devices.example.json`,
  `taskschd_install.ps1`, `README.md`, tests `tests/unit/test_findmy_keeper.py`.
  Scope commit mới: `findmy` (đã thêm vào allowlist §2 + precommit-check).
- **Chưa xong / còn lại**: Phase 0 (spike traffic + passkey trust + UA/IP —
  cần người dùng đăng nhập), Phase 2 nghiệm thu trên máy, cấu hình
  `devices.json` sau poll đầu tiên.

## Phase 0 — Spike kiểm chứng 3 giả định (bắt buộc trước khi tin keeper)

### 0a. Traffic thật của icloud.com/find
- `scripts/probe_traffic.py`: attach CDP vào Chrome do keeper mở, log mọi
  request vào `*fmip*` / `*icloud.com*` (URL, method, status, thời điểm),
  chạy ≥30' với tab Find mở treo.
- **Câu hỏi cần trả lời**: trang có tự gọi `refreshClient` khi treo không?
  Nhịp bao nhiêu? Parameters của `refreshClient` (clientId/dsid/build number)?
- Kết quả → ghi vào plan này, quyết định cơ chế poll chính: fetch chủ động
  trong page context (kế hoạch A) hay nghe trộm response (kế hoạch B).

### 0b. Passkey → trusted browser, sống qua đêm
- `keeper.py setup` (phiên bản spike): mở Chrome headed profile mới → người
  dùng tự đăng nhập: "Sign in with passkey" → Windows Hello → **tick
  "Trust this browser"** → vào được trang Find.
- Đóng Chrome hoàn toàn. Kiểm tra lần sau khi mở lại (cùng ngày): còn login
  không? Còn bị hỏi mã không?
- Để qua đêm (đóng máy/để yên ≥10h), mở lại: session sống không?
- **Câu hỏi**: passkey flow có tạo browser record trusted bền như
  password+2FA không?

### 0c. Độ bền trước 2 thay đổi môi trường
- Đổi số phiên bản UA giả lập (mô phỏng Chrome update) → session có sống
  không? (Nếu chết → pin version Chrome trong flags, và renew theo nhịp
  update ~4 tuần chứ không phải 90 ngày.)
- Ngắt mạng tạm / đổi IP mạng (tắt/bật Wi-Fi) → session có sống không?

**Cổng đi tiếp (exit gate)**: cả 0a–0c có đáp án viết ra đây. Nếu 0b thất bại
(passkey không đủ trust) → fallback: đăng nhập đầu tiên bằng password
(app-specific password KHÔNG dùng được cho FMIP → dùng chính Apple ID phụ,
một lần duy nhất, rồi session sống theo cookie; mọi lần gia hạn vẫn là
passkey nếu Apple cho). Nếu cả đường web session cũng đổ → quay về phương án
pyicloud đã thiết kế (có sẵn trong KNOWLEDGE §3.43 discussion).

## Phase 1 — Keeper lõi (sau khi 0 qua cổng)

- `findmy-browser\keeper.py`:
  - subcommands: `setup` (headed, tương tác), `run` (headless daemon),
    `renew` (headed gia hạn khi NEEDS_LOGIN), `status` (in trạng thái).
  - spawn Chrome flags tối thiểu: `--user-data-dir`, `--remote-debugging-port=9333`,
    `--no-first-run`, `--no-default-browser-check`. **Không** flag automation.
  - vòng lặp: mỗi 15' → fetch chủ động trong page context →
    `state\location.json` (lat/lon/time gốc của Apple/horizontalAccuracy/
    batteryLevel/upstream_id) + `state\history.jsonl` (append, xoay 30 ngày) +
    `state\status.json` (state, last_poll, next_renew_estimate).
  - health probe mỗi poll; lỗi xác thực → `NEEDS_LOGIN` + toast Windows
    (`msg` / PowerShell BurntToast fallback) rồi dừng poll, giữ browser sống.
  - quiet hours 23:00–06:59: không poll locate chủ động (vẫn giữ tab).
  - lọc thiết bị: cấu hình `devices.json` = `{ "<nickname>": "<upstream_id>" }`;
    mặc định log tất cả, ghi điểm cho thiết bị đầu tiên khớp nickname.
- `findmy-browser\devices.example.json`, `findmy-browser\README.md`.
- Task Scheduler: trigger LOGON, action chạy `pythonw keeper.py run`;
  restart chỉ khi process chết thật (không respawn khi NEEDS_LOGIN).
- Log xoay 7 ngày; log không chứa cookie/token.

## Phase 2 — Nghiệm thu trên máy này

| # | Kiểm tra | Pass khi |
|---|----------|----------|
| 1 | `setup` | Đăng nhập bằng passkey Windows Hello, không mật khẩu, tick Trust; script không yêu cầu secret nào |
| 2 | Persist | Tắt `run`, mở lại → vẫn login, không hỏi gì |
| 3 | Poll 24h | `location.json` cập nhật đều mỗi 15', `history.jsonl` đủ điểm |
| 4 | NEEDS_LOGIN | Xóa cookie session trong profile-thử → status.json báo, toast, KHÔNG tự login, không loop |
| 5 | Reboot | Reboot máy → Task Scheduler tự lên, session còn nguyên |
| 6 | Bảo vệ | Không file nào trong repo chứa cookie/session; profile nằm %LOCALAPPDATA%; lock file chặn double-launch |
| 7 | Quiet hours | Trong 23:00–06:59 không có request locate chủ động trong log |

## Phase 3+ (chưa làm, để sau — đã tách khỏi scope hiện tại)

- Writer thứ hai: `location.json` → Gist → tab PWA (đã có thiết kế riêng).
- Nếu muốn blast-radius nhỏ hơn: chuyển sang Apple ID phụ + Family Sharing
  (đã discuss; cần spike nhỏ xác nhận tài khoản phụ nhìn thấy iPhone chính).

## Cấu trúc file dự kiến

```
findmy-browser\
  PLAN.md            ← file này (commit)
  keeper.py          ← Phase 1
  requirements.txt   ← playwright (đã có sẵn global), msg/burnttoast
  devices.example.json
  README.md          ← cách chạy setup/renew/status
  (không commit state/ — runtime, nằm %LOCALAPPDATA%)
%LOCALAPPDATA%\FindMyBrowser\
  profile\           ← Chrome user-data-dir (cookie/session, DPAPI theo user)
  state\             ← location.json, history.jsonl, status.json
  logs\              ← keeper log xoay 7 ngày
```

## Rủi ro & đối sách

| Rủi ro | Đối sách |
|---|---|
| Passkey không tạo trust record bền (0b) | Fallback một lần password (Apple ID phụ), gia hạn sau vẫn passkey |
| Chrome update đổi UA đá session (0c) | Pin version Chrome trong flags; renew theo nhịp update |
| Apple đổi giao diện icloud.com/find | Fetch qua page context với selector ổn định; lỗi → NEEDS_LOGIN, không crash |
| PC tắt → hụt lịch sử | Apple giữ last-known; mở máy là có điểm mới ngay |
| Session lộ qua file profile | DPAPI theo user + ngoài repo + (khuyến nghị) Apple ID phụ |

## Ghi chú trung thực

Trần ~90 ngày + "Apple có quyền đổi luật bất cứ lúc nào" là sự thật đã thông
báo cho người dùng. Plan này không đảm bảo tuyệt đối; nó giảm xác suất revoke
về mức thấp nhất trong mọi phương án đã research (2026-12) và biến chu kỳ gia
hạn thành một lần chạm Windows Hello có báo trước.