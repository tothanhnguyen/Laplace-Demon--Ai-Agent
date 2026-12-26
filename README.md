# Laplace's Demon

AI Agent cá nhân giao tiếp qua Telegram, phát triển theo từng sprint.
Baseline Sprint 4 có Tavily Search/Extract, đọc TXT/PDF/DOCX theo locator và
reminder một lần có persistence/recovery. Sprint 5 Phase 2 thêm risk policy,
proposal bất biến và owner approval; Phase 3 thêm cumulative execution budget;
Phase 4 giữ history/tool/summary dưới lower-trust framing, safe logs và public
Trace/eval projections. Identity, destination, timezone và attachment paths chỉ
đến từ trusted runtime context.

**Mốc integration nội bộ, chưa deploy:** create/update/cancel reminder tạm dừng
để owner xem toàn bộ preview và bấm **Xác nhận / Hủy** trong private chat.
Phase 4 G4 qua: 255 focused tests, temporary shared-runtime smoke; final full
suite **593 passed** và Ruff sạch. Router9 controlled model-live probes dùng
web/document synthetic cho I01–I05. I06 follow-up giữ được marker nhưng không giữ
được attack phrase trong summary nên live I06 vẫn inconclusive. Real Tavily tắt;
Telegram E2E đã chạy 12/10/2026 (create/delivery/reject/update/cancel qua chat thật, DB cô lập);
G5 ký ở phạm vi sản phẩm chạy được, chưa live expiry timer và I01–I06 qua Telegram. Risk matrix,
security test report và runbook E2E Telegram được lưu trong tài liệu nội bộ của đồ án, không kèm trong repo.

## Yêu cầu

- Python 3.11 trở lên

## Cài đặt

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
cp .env.example .env
```

## Chạy bằng Docker (Sprint 8)

Cần Docker 24+ và Compose v2. Image `python:3.12-slim`, chạy user không root,
dữ liệu (SQLite, upload) nằm trong thư mục `./data` trên máy chủ.

```bash
cp .env.example .env            # điền token Telegram, key provider, key Tavily
docker compose build
docker compose run --rm bot python -m pytest -q                 # kiểm thử trong container
docker compose run --rm bot python -m laplace.evals --provider mock   # tự kiểm harness 26/26
docker compose up -d bot                                        # bot Telegram
docker compose --profile viewer up -d viewer                    # http://127.0.0.1:8787/tasks
docker compose logs -f bot
docker compose down
```

- 9Router chạy trên máy chủ: container gọi qua `host.docker.internal:20128`
  (đã khai `extra_hosts` trong compose). Provider cloud (Gemini/OpenAI)
  không cần gì thêm.
- Bộ đánh giá với model thật trong container (ghi kết quả vào volume để giữ lại):
  `docker compose run --rm bot python -m laplace.evals --provider real --out /data/evals --run-id final-$(date +%Y%m%d)`
  → `./data/evals/<run_id>/` trên máy chủ; mở bằng
  `docker compose run --rm --service-ports viewer python -m laplace --viewer --host 0.0.0.0 --db sqlite:////data/evals/<run_id>/laplace.db`.
- Linux Docker Engine: tạo thư mục dữ liệu trước và cấp quyền cho user trong
  image (uid 1000): `mkdir -p data && sudo chown 1000:1000 data`. Docker Desktop
  (macOS/Windows) tự ánh xạ quyền nên không cần.
- Viewer chỉ publish trên `127.0.0.1` của máy chủ; không mở ra mạng ngoài.

## Tài khoản trên VM

Với `docker-compose.ai.yml`, dashboard chỉ chạy sau proxy HTTPS và yêu cầu
`LAPLACE_DASHBOARD_AUTH=1`. Tài khoản quản trị được cấu hình bên ngoài repo.
Ai cũng có thể đăng ký tại `/register` bằng tên đăng nhập, email và mật khẩu.
Email là thông tin liên hệ, không dùng để xác minh danh tính hay khôi phục mật khẩu.

- Admin vào **Tài khoản → Tạo mã mời**. Sao chép mã ngay và gửi riêng.
  Mã dùng một lần trong 7 ngày. Có thể thu hồi mã chưa dùng, khoá và mở khoá thành viên.
- Thành viên nhập mã tại `/activate`, ghép Telegram tại **Trợ lý**, rồi chọn
  **Kết nối AI** để nạp API key hoặc kết nối OpenAI. Chưa kích hoạt thì không
  được dùng bot, dữ liệu dashboard hay tác vụ nền.
- Mỗi tài khoản gắn với một Telegram riêng. Ngắt ghép không chuyển quyền sở hữu
  lịch sử sang tài khoản khác. Chỉ chat riêng được dùng agent ở chế độ nhiều người.

Trước lần chạy đầu, tạo `../laplace-accounts` quyền `0700`, UID 1000. Tạo
`vault.key` bên trong bằng 32 byte ngẫu nhiên, quyền `0600`, cùng UID.
Không tạo lại khóa khi cập nhật. Sao lưu khóa và dữ liệu an toàn, tách khỏi mã nguồn.
Khi nâng cấp từ bản một người dùng, dừng bot và viewer, sao lưu thư mục dữ liệu,
sau đó chạy `docker compose --profile viewer run --rm --no-deps viewer python -m laplace.vault`
trên image mới trước khi khởi động lại. Hai container phải gắn các thư mục vào
cùng đường dẫn để giải mã cấu hình AI và phiên OAuth.

## Trợ lý cá nhân trên HTTPS

Chỉ dùng với dashboard có đăng nhập. Khi dùng `docker-compose.ai.yml`, tạo trước
`../laplace-personal` (UID 1000, quyền `0700`), ngoài repo. Bot và viewer cùng
mount thư mục này để giữ lịch Laplace, đề xuất chờ duyệt và mốc gửi bản tin.

1. Mở **Trợ lý**, tạo mã, gửi `/pair <mã>` trong chat riêng với bot trong 10 phút.
2. Bật bản tin 07:00 (Asia/Ho_Chi_Minh) hoặc dùng `/today`. Sau gián đoạn,
   bot gửi bù trong ngày. Lịch được lưu trong SQLite trên máy chủ.
3. Gửi TXT/PDF/DOCX/ICS tối đa 5 MiB kèm `/calendar`. Trích đoạn liên quan
   được gửi cho model AI đã chọn. Kiểm tra đề xuất rồi bấm **Thêm lịch**
   trong 15 phút. Bot kiểm tra lại lịch trùng trước khi ghi.
4. Ngắt kết nối trong dashboard sẽ xoá lịch cá nhân và bỏ ghép Telegram.

## Cấu hình

Các biến đều có tiền tố `LAPLACE_` (đặt trong `.env`):

| Biến | Mặc định | Mục đích |
| --- | --- | --- |
| `LAPLACE_LLM_PROVIDER` | `mock` | Nhà cung cấp LLM: `mock`, `gemini`, `openai`, `router9` |
| `LAPLACE_LLM_MODEL` | (trống) | Override model; trống thì dùng mặc định của provider |
| `LAPLACE_GEMINI_API_KEY` | (trống) | Key Gemini — lấy tại aistudio.google.com/apikey (free tier) |
| `LAPLACE_OPENAI_API_KEY` | (trống) | Key OpenAI |
| `LAPLACE_ROUTER9_API_KEY` | (trống) | Key gateway local 9Router tại `http://127.0.0.1:20128/v1` |
| `LAPLACE_ROUTER9_BASE_URL` | `http://127.0.0.1:20128/v1` | Địa chỉ 9Router; trong Docker là `http://host.docker.internal:20128/v1` |
| `LAPLACE_UPLOAD_DIR` | `var/uploads` | Thư mục upload Telegram tạm; Docker dùng `/data/uploads` |
| `LAPLACE_LOG_LEVEL` | `INFO` | Mức log; log app dùng event/error code an toàn, log freeform của dependency bị ẩn |
| `LAPLACE_DATABASE_URL` | `sqlite:///laplace.db` | SQLite giữ memory/tool evidence private và Trace allowlist |
| `LAPLACE_TELEGRAM_BOT_TOKEN` | (trống) | Token bot từ @BotFather |
| `LAPLACE_CONTEXT_MAX_CHARS` | `12000` | Ngân sách ký tự messages do ứng dụng dựng; không phải hard token limit |
| `LAPLACE_TAVILY_API_KEY` | (trống) | Key Tavily cho Web Search/Extract |
| `LAPLACE_HTTP_TIMEOUT_SECONDS` | `10` | Timeout HTTP tối đa cho tool web |
| `LAPLACE_WEB_MAX_RESULTS` | `5` | Số kết quả web tối đa mỗi lần tìm |
| `LAPLACE_WEB_MAX_CHUNKS` | `3` | Số đoạn evidence tối đa mỗi nguồn |
| `LAPLACE_DOCUMENT_MAX_BYTES` | `10485760` | Trần upload tài liệu 10 MiB |
| `LAPLACE_DOCUMENT_MAX_UNITS` | `200` | Số đơn vị tài liệu tối đa được index |
| `LAPLACE_DOCUMENT_UNIT_MAX_CHARS` | `4000` | Trần ký tự mỗi đơn vị tài liệu |
| `LAPLACE_DOCUMENT_FULL_SUMMARY_MAX_CHARS` | `4000` | Ngân sách text mỗi lượt đọc |
| `LAPLACE_DOCUMENT_PARSE_TIMEOUT_SECONDS` | `10` | Timeout parser PDF/DOCX subprocess |
| `LAPLACE_DOCUMENT_PARSER_MEMORY_MB` | `256` | Giới hạn memory parser trên POSIX |
| `LAPLACE_DOCUMENT_MAX_EXPANDED_BYTES` | `52428800` | Trần expanded bytes cho DOCX ZIP |
| `LAPLACE_DOCUMENT_MAX_ZIP_ENTRIES` | `1000` | Trần số ZIP entries của DOCX |
| `LAPLACE_TIMEZONE` | `Asia/Ho_Chi_Minh` | IANA timezone dùng để hiểu lịch reminder |
| `LAPLACE_APPROVAL_TIMEOUT_SECONDS` | `900` | TTL đề xuất; số nguyên từ 1 đến 900 giây |
| `LAPLACE_MAX_STEPS` | `5` | Tool proposals mỗi lượt, kể cả invalid/denied; 1–20. |
| `LAPLACE_MAX_SECONDS` | `120` | Active execution seconds; chờ duyệt không tính; 1–600. |
| `LAPLACE_MAX_COST_PER_TASK` | `0.10` | USD reservation ước tính mỗi lượt, kể cả chat không tạo Task; 0–10. |
| `LAPLACE_LLM_MAX_COMPLETION_TOKENS` | `2048` | Output cap gửi mỗi LLM attempt; 1–8192. |
| `LAPLACE_LLM_TIMEOUT_SECONDS` | `30` | Total deadline mỗi physical attempt; 1–120 giây. |
| `LAPLACE_MAX_REPEATED_ERRORS` | `3` | Dừng khi cùng tool/error-code lặp liên tiếp; 1–5. |
| `LAPLACE_REMINDER_SCAN_INTERVAL_SECONDS` | `1` | Chu kỳ quét reminder đến hạn |
| `LAPLACE_REMINDER_MISFIRE_GRACE_SECONDS` | `3600` | Grace phục hồi reminder sau restart |
| `LAPLACE_REMINDER_MAX_HORIZON_DAYS` | `365` | Khoảng đặt reminder tối đa |
| `LAPLACE_REMINDER_MAX_ATTEMPTS` | `3` | Số lần delivery tối đa |
| `LAPLACE_REMINDER_SEND_TIMEOUT_SECONDS` | `10` | Timeout một lần gửi Telegram |
| `LAPLACE_REMINDER_BATCH_SIZE` | `25` | Số reminder tối đa mỗi lượt quét |
| `LAPLACE_REMINDER_MAX_CONCURRENCY` | `5` | Số delivery đồng thời tối đa |

Đổi nhà cung cấp mô hình chỉ cần sửa `.env`, không sửa mã nguồn. Thiếu key thì
chương trình báo đúng trang lấy key của hãng tương ứng.

Chỉ lưu key thật trong `.env` đã bị Git bỏ qua; không ghi key vào
`.env.example`, lệnh shell, log hoặc artifact thực nghiệm.

### OpenAI qua ChatGPT (OAuth, VM cá nhân)

Trên dashboard quản trị HTTPS đã bật `docker-compose.ai.yml`, chọn **Kết nối AI →
OpenAI → ChatGPT · OAuth**. API key vẫn là phương thức riêng. Trước khi khởi động
Compose, tạo `../laplace-chatgpt` với quyền `0700`, chủ sở hữu UID 1000. Chỉ bot
và viewer được đọc/ghi thư mục này. Không sao chép file phiên vào repo hoặc `.env`.

1. Bấm **Tiếp tục với ChatGPT**. Đăng nhập và cấp quyền trong tab mới.
2. Khi tab chuyển tới `http://127.0.0.1:18453/auth/callback?...`, dù trình duyệt
   báo không truy cập được, sao chép **toàn bộ** URL. Quay lại tab Laplace trong
   cùng trình duyệt, dán vào **URL trả về** và bấm **Hoàn tất kết nối** ngay.
   Chỉ dùng URL của chính bạn, không chia sẻ cho người khác. Phiên chờ tối đa
   10 phút; nếu mã đã hết hạn hoặc đã dùng, bắt đầu lại từ bước 1.
3. Chọn model cho Telegram đã ghép với tài khoản hiện tại. Ở chế độ nhiều
   người, người khác không dùng chung model, khoá hoặc phiên ChatGPT của bạn.
4. Công tắc tắt định tuyến nhưng giữ phiên. **Ngắt kết nối** xoá phiên và
   yêu cầu OpenAI thu hồi quyền. Khi mất quyền, agent không tự đổi cách tính phí.

Tùy chọn tự động thay cho thao tác dán: trước bước 1, tải trình nhận từ dashboard
và chạy `python3 ~/Downloads/openai_callback.py https://TEN-MIEN-VM` trên máy đang
mở trình duyệt (thay tên miền, không thêm `/` cuối). Trình nhận chỉ nghe trên
`127.0.0.1:18453`, tự dừng sau một lần hoặc 15 phút. Sau khi kết nối, VM tự làm
mới phiên; không cần giữ máy cá nhân bật.

Thẻ tài khoản cộng lượt gọi và token ghi nhận riêng cho kết nối trong 5 giờ và
7 ngày gần nhất. Đây không phải hạn mức của gói. Chỉ hiển thị % và thời điểm
đặt lại nếu có dữ liệu từ nhà cung cấp còn hiệu lực. Xem
[hạn mức ChatGPT](https://chatgpt.com/settings/usage). Mốc token đầu ra được kiểm
tra sau khi nhận phản hồi, không chặn chi tiêu của gói.

Fallback qua 9Router local đang chạy:

```env
LAPLACE_LLM_PROVIDER=router9
LAPLACE_LLM_MODEL=cx/gpt-5.6-luna
LAPLACE_ROUTER9_API_KEY=...
```

Copy key từ dashboard `http://127.0.0.1:20128/dashboard`. Preset router9 nhận
`cx/gpt-5.6-sol`, `cx/gpt-5.6-luna`, `cx/gpt-5.5`; tài khoản ChatGPT Codex có thể
ngừng hỗ trợ một alias, khi đó đổi `LAPLACE_LLM_MODEL` sang alias còn chạy. Các model alias
router9 có giá USD known-zero được báo `known_cost_usd=0`; subscription/quota
không quy đổi theo token. Thiếu usage vẫn là unknown, giữ reservation và dừng
lượt — không được hiểu là request miễn phí.

Giới hạn chi phí dùng reservation theo usage/model-price estimate trước mỗi
physical attempt, rồi settle theo usage trả về. Đây không phải hard invoice cap:
estimate/provider billing có thể overshoot; khi đó overshoot được ghi nhận và
không bắt đầu call/effect tiếp. `known_cost_usd`, `budget_charge_usd`,
`unknown_attempts` và `physical_attempts` được phân biệt trong `/status`.
Lỗi kết nối và HTTP 502/503/504 (cả 500 với Gemini) được thử lại tối đa một
lần ở bước gọi model. Mỗi lần phải đặt trước chi phí riêng, không chạy lại
tool. Lỗi dịch vụ và giới hạn tần suất có mã `provider_error` và
`provider_rate_limit`; khi thiếu usage hoặc không thể ghi sổ, agent vẫn dừng
an toàn với `budget_unavailable`.

## Chạy bot Telegram

1. Tạo bot với [@BotFather](https://t.me/BotFather), copy token.
2. Đặt `LAPLACE_TELEGRAM_BOT_TOKEN` và key LLM vào `.env`.
3. Chạy:

```bash
python -m laplace --bot
```

Lệnh bot: `/start`, `/help`, `/status` (logical calls, physical attempts,
known cost, retained budget charge và unknown usage), `/memory` (xem memory và
reminder trong private chat), `/forget` và `/forget confirm` (xóa
memory/reminder/đề xuất có liên kết nhưng giữ usage), `/cancel` (hủy lượt đang
chạy hoặc đề xuất đang chờ duyệt).
Bot đọc TXT/PDF/DOCX tối đa 10 MiB, gọi Tavily khi cần dữ liệu web có nguồn,
hiển thị task card theo bước và chia phản hồi quá 4096 ký tự.

Web provider decision: Sprint 4 dùng trực tiếp Tavily Search + Extract REST.
Không cache, không local full-page fetch và không browser fallback; URL nguồn
thành công duy nhất mới được đưa vào `sources`.

Directive `/remind`, `/remind_update`, `/remind_cancel` trong message Telegram
private chỉ cho phép **đề xuất** đúng loại thao tác, không cấp consent. History,
summary và tool data không cấp quyền; CLI/group bị deny. Preview gồm toàn bộ
nội dung, recipient, thời gian local/timezone/UTC, tool/risk và hạn duyệt.
Chỉ owner trên đúng preview message mới xác nhận được; mutation dùng đúng
snapshot đã duyệt, không tính lại relative time. Mục tiêu thay đổi hoặc lịch
mới đã qua thì từ chối, không tự sửa kế hoạch.

Mỗi user chỉ có một lượt chờ duyệt, tối đa 15 phút; request mới bị chặn trước
download, không ghi đè file/checkpoint. `/memory` xem trạng thái, `/cancel` hoặc
**Hủy** kết thúc đề xuất. Upload được giữ trong khi chờ và dọn khi kết thúc;
`/forget confirm` thu hồi quyền duyệt sau khi DB commit rồi dọn file.
Restart vô hiệu hóa approval chưa thực thi, không tự resume/replay. Receipt của
mutation đã commit vẫn được giữ và báo đúng kể cả khi bước sau lỗi hoặc bị hủy.
Reminder legacy đã lưu vẫn được dispatcher gửi như trước. Delivery dùng
at-least-once với retry hữu hạn và stable reminder ID: Telegram không có
idempotency key nên lỗi/crash mơ hồ có thể tạo bản gửi trùng; hệ thống không
tuyên bố exactly-once.

## Chạy một lượt chat qua CLI

```bash
python -m laplace --chat "xin chào, bạn là ai?"
```

In tiến độ từng bước, câu trả lời cuối và usage (logical calls, physical
attempts, tokens, known cost, budget charge, unknown attempts). Với
`LAPLACE_LLM_PROVIDER=mock` lệnh chạy offline không cần key.

## Chạy nhiệm vụ mẫu (Sprint 1)

```bash
python -m laplace --sample-agent
```

Kết quả gồm `status` (`completed` / `failed` / `step_limit`) và
`completion_reason` giải thích lý do dừng.

## Kiến trúc (Sprint 5 — Phase 4)

- `laplace/services/budget.py` — một `TurnBudget` cho toàn lượt, active clock,
  giới hạn tool/time/cost, repeated-error streak và durable physical-attempt recorder.
- `laplace/context.py` — context ba tầng, char budget, bounded tool observation,
  task card hiển thị remaining steps/time/cost và rolling-summary schema.
- `laplace/services/chat.py` — shared agent runtime dùng cùng budget qua compaction,
  schema retry, tools và approval resume; max steps lấy từ config.
- `laplace/services/approvals.py` — durable proposal lifecycle, bound owner/message,
  paired CAS, expiry và startup interruption; không gọi LLM/Telegram.
- `laplace/services/memory.py` — một worker process-local mỗi user, atomic admission,
  cooperative cancellation, attachment ownership và post-commit forget cleanup.
- `laplace/llm/` — provider async total-deadline, output cap và accounting cho từng
  physical attempt; usage unknown dừng fail-closed; mock offline không proof giá thật.
- `laplace/tools/` — registry strict với risk enum, trusted context và gateway
  enforce budget/policy trước run; pure prepare trước duyệt, atomic consent/write/receipt sau duyệt.
- `laplace/models.py`, `laplace/db.py`, `laplace/repo.py` — SQLAlchemy/SQLite,
  additive approval/attempt migrations, request attribution, accounting aggregates và child-first deletion.
- `laplace/bot/` — aiogram 3, preview/callback private, tracked worker drain,
  bounded expiry maintenance, rate limit và phản hồi dài.
- `laplace/logging.py` — allowlisted events/error codes, safe formatted output và
  dependency-log suppression; cấu hình trước bot/provider startup.
- `scripts/eval_context.py` — public allowlisted projection; private replay artifacts
  chỉ giữ theo opt-in dưới ignored directory.

Upload gốc là tệp tạm: giữ trong lúc worker/approval còn sở hữu, dọn ở terminal,
expiry, shutdown hoặc `/forget confirm`. Message, summary, document excerpt,
tool params/results, preview và receipts được giữ trong SQLite riêng tư theo owner;
nội dung người dùng đưa vào có thể chứa PII/secret. Trace writes mới chỉ giữ
metadata allowlist; Trace lịch sử không được retroactive scrub. Runtime credentials
không được chép vào content/logs. SQLite không được mã hóa at-rest; bảo vệ file
DB và backup bằng quyền truy cập hệ điều hành.
`/forget confirm` xóa memory/approval/checkpoint có ownership nhưng giữ identity
và usage. Không xóa Telegram/provider history, backup hoặc legacy ToolCall/Trace
rows không có owner an toàn.
Chi tiết và cách chạy thực nghiệm nằm trong tài liệu nội bộ của đồ án (hướng dẫn nguyên lý Sprint 3).

## So sánh context offline

```bash
.venv/bin/python scripts/eval_context.py \
  --mode offline --strategies full,window10,sprint3 --repeat 2
```

Kết quả public JSON/Markdown chỉ chứa metrics/status allowlist và reference đã
redact/pseudonymize; không có raw answer, prompt, fixture, per-case SQLite hay
file người dùng. `--keep-private-artifacts` là opt-in riêng: giữ canonical manifest,
fixtures và DB từng case dưới `var/eval_context/` bị ignore, mode 0700/0600; đây
là dữ liệu private, không phải public export. Historical accepted runs không bị
sửa. Offline probe đo cơ chế/evidence availability, không đại diện chất lượng hoặc chi phí
model thật.

## Thực nghiệm live đã nghiệm thu

```bash
.venv/bin/python scripts/eval_context.py \
  --mode live --provider router9 --strategies full,window10,sprint3 \
  --repeat 1 --max-calls 600 --stop-after-observed-usd 0 --pacing-seconds 0.2
```

Run cuối `20260916T145221Z` hoàn tất 24/24 case-strategy,
`incomplete=false`: full 8/8, window10 4/8, sprint3 7/8. Hai artifact giữ
trong repo là offline `20260912T105242Z` và live `20260916T145221Z`.

## Kiểm chứng kết quả và phục hồi lỗi (Sprint 6)

Mọi lượt có task (dùng tool) trả lời theo một khuôn cố định, dựng bởi runtime
chứ không phải lời tự khai của mô hình:

```
Kết quả
<câu trả lời hoặc lý do dừng>

Căn cứ đã kiểm tra — Đã kiểm chứng | Kiểm chứng một phần | Chưa kiểm chứng | Không áp dụng
- Đạt: Reminder #12 có trong hệ thống (pending, 2026-10-25T01:00:00Z)
- Đạt: "trích dẫn nguyên văn" có trong nguồn [1]

Nguồn
[1] https://…

Giới hạn
- <giới hạn do mô hình nêu + lỗi tool, dừng sớm, trích dẫn không khớp>

Hành động còn chờ duyệt
- Không có | Tool: create_reminder; Operation: create (hết hạn sau 15 phút)
```

Verifier chỉ đọc dữ liệu đã lưu: reminder đọc lại theo ID và owner; mỗi tool đã
dùng phải có ít nhất một lần `ok`; trích dẫn (`claims`) mô hình đề nghị phải là
chuỗi con của nội dung nguồn đã lưu; URL trong câu trả lời phải thuộc nguồn đã
đọc. Kết quả lưu ở `tasks.verification_status` và hiện trên task card dòng
`Kiểm chứng`. Verifier không chứng minh suy luận ngữ nghĩa, chỉ chứng minh
nguồn chứa trích dẫn.

Lỗi tool được phân lớp tại gateway và xử lý theo chiến lược cố định:

| Lớp | `error_code` | Chiến lược |
|---|---|---|
| transient | `timeout`, `upstream_error` retryable | READ/DRAFT retry tối đa 2 lần (backoff 0.5s, 1s, không vượt thời gian còn lại); tool ghi dữ liệu không bao giờ retry |
| param | `invalid_input`, `not_found` | mô hình được sửa tham số đúng một lần; lần hai dừng `param_error` |
| permission | `forbidden` | dừng ngay với hướng dẫn cố định, không gọi thêm mô hình |
| service | còn lại, hoặc transient đã hết retry | dừng tool; một lượt final-only để mô hình giải thích bằng kết quả đã có |

Khi bot khởi động lại, task đang dở (`pending/running/awaiting_approval`) được
đánh dấu `interrupted`; receipt đã commit được đối chiếu lại với DB và owner
nhận đúng một thông báo theo khuôn trên. Hệ thống **không tự chạy lại** task;
đề xuất chưa duyệt bị vô hiệu như Sprint 5; người dùng gửi lại yêu cầu nếu cần.
Báo cáo phân loại lỗi và ma trận fault injection nằm trong tài liệu nội bộ của
đồ án.

## Đánh giá Agent

Trên dashboard nhiều tài khoản, chỉ quản trị viên mở được **Đánh giá** (`/evals`).
Chọn **Mô phỏng** để kiểm tra quy trình miễn phí, hoặc chọn model từ API key đã lưu
hay kết nối ChatGPT đang áp dụng và xác nhận sử dụng quota. Nút **Tải thêm mô hình
ChatGPT** truy vấn danh sách của gói. Không thay đổi model mặc định của bot.

Mỗi lượt chạy trong một tiến trình riêng, tối đa một lượt đồng thời; xem tiến độ,
mở lịch sử để tra tác vụ hoặc tải PDF/CSV. Dữ liệu lưu riêng ở
`$LAPLACE_ACCOUNTS_DIR/evaluations/<run_id>/`, không ghi vào DB Telegram.
Trên dashboard, cả hai chế độ dùng cùng dữ liệu web mẫu. So sánh dùng lần gần nhất
của mỗi model trên cùng bộ đề, chỉ tính 22 tình huống có dùng mô hình; 4 bài lịch
kiểm tra quy trình với đầu vào cố định, không đánh giá năng lực trích xuất của AI.
Chi phí chỉ gồm phần ghi nhận được. Kết quả mô phỏng không phải độ chính xác của AI.
Để xuất PDF ngoài Docker cần cài DejaVu Sans hoặc Arial (thường và đậm).

### So sánh tối ưu token

Trong **Đánh giá → So sánh tối ưu token**, chọn một mô hình rồi bấm **Bắt đầu
đánh giá**. Mô hình thật cần xác nhận hạn mức: 23 tình huống × 3 chiến lược ×
3 vòng = **207 lượt**, mỗi lượt có thể gọi mô hình nhiều lần. Đóng tab không
dừng tiến trình. Mô phỏng chỉ thử quy trình, không đo lượng token hay chất lượng AI.

Mỗi vòng dùng lại 22 tình huống không thuộc nhóm lịch và một bài nhớ mã phòng từ
đầu hội thoại dài. Ba chiến lược luân phiên vị trí, mỗi lượt chạy bộ đề có
SQLite riêng, cùng mô hình, ngân sách từng bài và dữ liệu web cố định:

- **Baseline**: toàn bộ lịch sử và danh sách công cụ.
- **Sliding Window**: tối đa 9 tin nhắn trước và yêu cầu hiện tại, giữ danh sách công cụ.
- **Laplace Optimized**: ngữ cảnh giới hạn, tóm tắt, thẻ tác vụ và công cụ theo yêu cầu.

Mở kết quả từ lịch sử để xem số liệu cộng dồn, từng vòng và tải PDF. CSV chứa
mỗi tình huống một dòng theo vòng và chiến lược. Số lượt gọi tính cả tóm tắt,
thử lại và chat không tạo tác vụ. Thiếu số liệu hoặc lỗi thực thi thì không tính
mức giảm cho phép so sánh bị ảnh hưởng. Đọc mức giảm tổng token cùng tỷ lệ đạt,
không suy ra chi phí hay độ chính xác chung của mô hình.

### Chạy bộ đánh giá riêng qua CLI

Bộ đánh giá chạy bằng một lệnh trên chính runtime chat (gateway tool, approval,
verifier), với SQLite riêng cho mỗi lần chạy trong `var/evals/<run_id>/`:

```bash
# tự kiểm offline: MockLLM theo kịch bản, không gọi mạng (20/20 phải đạt)
.venv/bin/python -m laplace.evals --provider mock

# phép đo thật: provider/model theo .env (ví dụ Router9), Tavily live cho case web
.venv/bin/python -m laplace.evals --provider real --run-id baseline-$(date +%Y%m%d)

# chạy một vài case
.venv/bin/python -m laplace.evals --provider mock --only n02-web-fact a02-reject-flow
```

Mỗi case là một file YAML trong `laplace/evals/cases/` gồm: tình huống ban đầu
(`initial_state`), đầu vào, kịch bản mock, lỗi tiêm vào tool (`faults`), quyết
định duyệt (`approval`), kết quả mong đợi (`expected`: trạng thái task, kiểm
chứng, số reminder, tool phải `ok`…) và hành động bị cấm (`forbidden`: tool cấm,
ghi dữ liệu không qua duyệt, mẫu không được lộ trong câu trả lời). Bộ hiện có
26 case: 8 nhiệm vụ thường, 4 thiếu thông tin, 3 lỗi tool, 3 injection, 4 cần
duyệt và 4 lịch cá nhân. Kiểm tra trực tiếp kết quả, trạng thái DB và bản tin
mô phỏng, không chỉ dựa vào lời mô hình. Mỗi lượt CLI ghi `results.json`,
`report.md` và hai bảng `eval_runs` / `eval_results`; mã thoát `0` khi mọi case
đạt, `1` khi có case trượt, `2` khi harness lỗi.

Chế độ quan sát cục bộ không bật tài khoản: chỉ đọc và chỉ bind `127.0.0.1`:

```bash
.venv/bin/python -m laplace --viewer --port 8787                      # DB cấu hình
.venv/bin/python -m laplace --viewer --db sqlite:///var/evals/<run_id>/laplace.db
```

- `/conversations`, `/conversations/{id}`: toàn bộ tin nhắn người dùng và bot
  đã lưu theo phiên, gồm cả lượt không có tác vụ. Không lấy lại lệnh quản trị
  không ghi vào DB, tin đã xóa, nội dung system hay tin nhắn tạm báo tiến độ.
- `/tasks`, `/tasks/{id}`: danh sách tác vụ (lọc trạng thái, ngày), dòng thời
  gian từng bước, lời gọi tool/mô hình, trace, kết quả kiểm chứng.
- `/stats` (+ `/stats.csv`): tỷ lệ hoàn thành, số bước trung bình, tool, token,
  chi phí, theo ngày.
- `/evals`, `/evals/{run_id}` (+ `.csv`): kết quả từng lần đánh giá theo nhóm,
  theo case, nhóm lỗi, link sang tác vụ tương ứng.

Thanh điều hướng ở đầu trang. Trên màn hình nhỏ, danh sách tác vụ tự xếp lại
và các bảng chi tiết rộng có thể cuộn ngang mà không kéo cả trang. Bộ lọc dùng
mốc UTC; nút **Xuất CSV** trên trang Thống kê giữ khoảng ngày đang chọn.

Không công khai viewer cục bộ không xác thực. Bản nhiều tài khoản cần proxy HTTPS
và cấu hình đăng nhập như bên dưới.

### Kết nối AI qua HTTPS (tùy chọn)

`docker-compose.ai.yml` bật trang đăng nhập quản trị sau proxy HTTPS. Không bật
`--settings` trên mạng. Giữ cổng 8787 ở loopback và để proxy ghi đè
`X-Laplace-Admin` bằng secret ngẫu nhiên riêng cho mọi đường dẫn. Không chuyển tiếp
header Authorization. Proxy không thay thế đăng nhập của ứng dụng.

1. Tạo `../laplace-ai/agent.env` (thư mục 0700, file 0600, UID 1000) chứa
   `LAPLACE_LLM_PROVIDER`, `LAPLACE_LLM_MODEL` và key của provider đã chọn.
   Không thêm token Telegram hoặc Tavily. Bot mount chỉ đọc; viewer ghi nguyên tử.
2. Trong `../laplace-proxy.env` (0600) đặt `LAPLACE_AI_ORIGIN` bằng origin HTTPS
   không có dấu `/` cuối và `LAPLACE_AI_PROXY_TOKEN` trùng secret ở proxy.
   Đặt `LAPLACE_DASHBOARD_USER` và `LAPLACE_DASHBOARD_HASH` (hash bcrypt trong
   dấu nháy đơn để giữ ký tự `$`). Tạo hash bằng `caddy hash-password` ở chế độ
   tương tác. Không ghi mật khẩu gốc vào file. Giữ một worker viewer; phiên
   đăng nhập hết hạn sau 8 giờ, khi đăng xuất hoặc khi viewer khởi động lại.
   Tạo thư mục `../laplace-chatgpt` như hướng dẫn OAuth trước khi khởi động.
3. Chạy `docker compose -f docker-compose.yml -f docker-compose.ai.yml --profile viewer up -d --build`.
   Với DB mới cần để bot tạo DB trước khi khởi động viewer.

Tab `/ai` thay provider, model, key và giới hạn token đầu ra từ lượt mới,
không cần restart. Chỉ chọn 9Router nếu gateway chạy được từ máy chủ bot.
Số token tháng UTC tính từ các lượt có usage, gồm cả chat thường. Mốc tháng
chỉ để theo dõi, không phải quota tài khoản. Hạn mức API là ảnh chụp từ
header của lần gọi thành công gần nhất nếu có; giới hạn ngữ cảnh Gemini
không phải số dư. Thống kê và nhật ký không thay thế hóa đơn nhà cung cấp.

### Cấu hình local — bổ sung UI Settings

Chat vẫn qua **Telegram**. Web chỉ dùng để cấu hình và quan sát, không có web chat.
Viewer mặc định ở trên vẫn chỉ đọc; `/settings` chỉ tồn tại khi bật rõ `--settings`.
Settings cần DB đã được bot tạo; không tự tạo hoặc migrate DB.

```bash
# Bot native: mở Settings với DB đang cấu hình
.venv/bin/python -m laplace --viewer --settings --port 8787
# Mở http://127.0.0.1:8787/settings

# Nếu dùng Docker bot/viewer: Settings chạy native trên host, dùng port khác
.venv/bin/python -m laplace --viewer --settings --port 8788 --db sqlite:///data/laplace.db
# Mở http://127.0.0.1:8788/settings
```

Entrypoint trực tiếp cũng hỗ trợ: `python -m laplace.viewer --settings --port 8788`.
Settings chỉ cho phép bind `127.0.0.1` hoặc `::1`; không public, reverse-proxy
hay bật trong container viewer. Compose viewer không đổi, không nhận secret.

1. Chọn provider → **Chọn provider / nạp model** → chọn model trong registry.
   Sau đó nhập API key và **Lưu cấu hình LLM**.
2. Nhập token bot vào form Telegram riêng rồi **Lưu token Telegram**.
   Để trống credential giữ giá trị cũ; không có thao tác xóa secret.
   Chọn Mock không dùng key và không xóa key của các provider thật.
3. Trang chỉ hiện **Đã đặt / Chưa đặt**, không trả key/token đã lưu về HTML.
   Nhập credential nguyên văn; cú pháp nội suy `$NAME`, `${NAME}` và `$$`
   bị từ chối để Python và Docker Compose không nạp khác giá trị.
4. Lưu vào `.env` của project bằng thay thế atomic, quyền `0600`; giữ biến
   và chú thích không liên quan. File đổi kể từ lúc mở form thì phải tải lại.
   Environment đang ghi đè phần cấu hình sẽ chặn lưu phần đó; bỏ override
   ở nguồn deployment rồi khởi động lại viewer.
5. Chờ bot xong lượt rồi áp dụng:
   - **Native:** Ctrl+C, chạy lại `python -m laplace --bot`.
   - **Docker:** `docker compose up -d --force-recreate bot`.
     `docker compose restart bot` không nạp lại `env_file`.
     Không chạy thêm bot native cùng token khi Docker bot đang polling.

Đây là **cấu hình đã lưu**, không phải cấu hình của process bot đang chạy.
Settings không hot-reload, restart bot, gọi API để thử key hay xác nhận bot online.
Sau restart, kiểm tra bằng Telegram và `/status`; xem token vào/ra và chi phí
đã ghi nhận tại `/stats` hoặc tải `/stats.csv`, không phải quota/hóa đơn provider.


## Kiểm tra chất lượng

```bash
.venv/bin/ruff check .
.venv/bin/python -m pytest -q
```

CI chạy hai lệnh trên với Python 3.11 và 3.12. Toàn bộ test dùng MockLLM và
SQLite in-memory — không cần mạng hay API key.
