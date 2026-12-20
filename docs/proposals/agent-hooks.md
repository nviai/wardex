# Đề xuất: Agent Hooks cho Claude Code và Codex

Trạng thái: **Phase 0–4 đã triển khai** (T1–T5, C1, C2, S1–S5, Q1, giao diện app/web, tầng LLM; xem [agent-hooks.md](../agent-hooks.md) và mục 8, 10). Đã đo end-to-end với Claude Code thật (10.7); Codex mới được đối chiếu với mã nguồn, chưa chạy thật.
Ngày: 2026-11-21
Phạm vi: server Wardex (`wardex/`), CLI (`wardex hook`), web dashboard (`apps/wardex-web`). Màn Agent Hooks của app macOS cũ (`apps/wardex-mac`) đã gỡ cùng app ngày 2026-12-20

---

## 1. Tóm tắt

Wardex cung cấp một **hook server** chạy chung trong server chính. Claude Code và Codex gọi tới nó ở các thời điểm như PreToolUse, PostToolUse, SessionStart và PreModelSwitch. Mục tiêu có ba nhóm:

1. **An toàn:** chặn hoặc hỏi lại trước những lệnh nguy hiểm, và không để secret bị ghi vào code.
2. **Tiết kiệm token:** đưa cho model output ngắn hơn mà không mất thông tin cần thiết.
3. **Giữ cache:** cảnh báo trước những hành động làm mất prompt cache.

Có ba nguyên tắc bắt buộc:

- **Mọi tính năng đều có công tắc riêng,** với ba trạng thái `off`, `shadow` và `on`, và có thể tắt ngay lập tức mà không phải khởi động lại Claude Code hay Codex.
- **Mọi tính năng đều được đo hiệu quả.** Số liệu được lưu cục bộ, mặc định không lưu nội dung, theo cùng nguyên tắc với [usage-analytics.md](../usage-analytics.md).
- **Luật cố định là mặc định, LLM chỉ là tùy chọn.** Tầng LLM dùng model local của Wardex và mặc định tắt.

---

## 2. Cơ sở kỹ thuật (đã kiểm tra trong tài liệu)

| Khả năng | Claude Code | Codex CLI |
|---|---|---|
| Hook kiểu HTTP, POST thẳng tới URL | Có (`type: "http"`) | Chưa thấy, chỉ có `type: "command"` |
| PreToolUse: chặn (`permissionDecision: deny`) | Có | Có |
| PreToolUse: hỏi lại (`ask`) | Có | Chưa hỗ trợ |
| PreToolUse: viết lại input (`updatedInput`) | Có | Có (Bash) |
| PostToolUse: thêm context (`additionalContext`) | Có | Có |
| PostToolUse: **thay output** (`updatedToolOutput`) | Có, với cả tool có sẵn và tool MCP | **Chưa xác minh** |
| `PreModelSwitch` (có `context_tokens`, `prompt_cache_warm`) | Có (v2.1.251+) | Không có |
| `SessionStart` khi resume (có `prompt_cache_likely_expired`, `estimated_cache_write_usd`) | Có (v2.1.251+) | Chưa xác minh |
| Chặn khi hook lỗi (`onFailure: "block"`) | Có | Tự xử lý bằng exit code của CLI |

Nguồn: [Claude Code Hooks](https://code.claude.com/docs/en/hooks), [Claude Code Prompt caching](https://code.claude.com/docs/en/prompt-caching), [Codex hooks guide](https://codex.danielvaughan.com/2026/04/15/codex-cli-hooks-complete-guide-events-policy-patterns/). Phần Codex lấy từ nguồn bên thứ ba, cần đối chiếu lại với tài liệu chính thức của OpenAI trước khi triển khai.

### Mức độ kiểm chứng dùng trong tài liệu

- 📘 **Có trong tài liệu chính thức:** cơ chế chắc chắn tồn tại.
- 📊 **Có số đo từ bên thứ ba:** họ tự công bố, chúng ta chưa tự đo lại.
- 💡 **Giả thuyết:** con số ở mục "kết quả mong đợi" là **mục tiêu cần kiểm chứng** bằng chế độ shadow (mục 5), không phải cam kết.

---

## 3. Kiến trúc

```
Claude Code ──(type: http, X-Wardex-Hook-Token)────────┐
                                                     ▼
Codex, Claude Bash/SessionStart ──(type: command)──► <base>/hooks/wardex-hook ──► POST /v1/hooks/{agent}/{event}
                           (shim sh + curl: kiểm tra     │
                            pause, gửi stdin, in JSON,   ├─ 1. Kiểm tra công tắc (master, tính năng, agent, project)
                            trả exit code)               ├─ 2. Luật cố định (regex, parser, giới hạn kích thước)
                                                         ├─ 3. (tùy chọn) Tầng LLM qua engine pool
                                                         ├─ 4. Áp dụng theo mode: on → trả quyết định;
                                                         │                       shadow → trả rỗng, chỉ ghi log
                                                         └─ 5. Ghi số liệu → hooks.sqlite3
```

- **Router:** `wardex/api/hooks_routes.py`, gắn bằng `Depends(verify_inference_api_key)` giống `websearch_router` (`wardex/server.py:824`).
- **CLI:** `wardex hook <event> --agent codex|claude` (shim Python). Từ 2026-11-27, hook được cài dùng shim `sh` + `curl` (`<base>/hooks/wardex-hook`) thay cho shim Python; shim Python chỉ còn dùng khi máy không có `curl` (xem 10.4).
- **Cài hook vào agent:** mở rộng `wardex/integrations/claude.py` và `codex.py`. Có thể ghi vào settings của agent, hoặc truyền lúc launch: phía Claude Code là `--settings`, phía Codex là `-c` hoặc `hooks.json`. Hai cách truyền lúc launch cần thử nghiệm trước.
- **Tách việc "đăng ký" khỏi việc "bật":** hook luôn được đăng ký trong cấu hình của agent, còn việc bật hay tắt do **server quyết định ở mỗi request**. Tắt một tính năng thì server trả về rỗng (tương đương "không có ý kiến") ngay ở request tiếp theo, không cần sửa cấu hình agent hay khởi động lại.

---

## 4. Danh sách tính năng

Ký hiệu agent: **CC** = Claude Code, **CX** = Codex. ✅ hỗ trợ, ⚠️ hỗ trợ một phần hoặc chưa xác minh, ❌ không hỗ trợ.

### Tổng quan

> **Cập nhật 2026-12-11:** T1–T5, C1 và C2 đã bị gỡ; thêm S6 (phát hiện prompt injection). Xem [mục 11](#11-bỏ-tính-năng-tiết-kiệm-token-2026-12-11).

| ID | Tính năng | Nhóm | Hook | CC | CX | Cần LLM | Mặc định khi bật master |
|---|---|---|---|---|---|---|---|
| T1 | Viết lại lệnh để in ra gọn hơn | Token | PreToolUse | ✅ | ✅ | Không | shadow |
| T2 | Nén output lệnh | Token | PostToolUse | ✅ | ⚠️ | Không | shadow |
| T3 | Thay log test bằng danh sách test fail | Token + chất lượng | PostToolUse | ✅ | ⚠️ | Không (LLM tùy chọn) | shadow |
| T4 | Chặn đọc file lãng phí | Token | PreToolUse | ✅ | ⚠️ | Không | shadow |
| T5 | Cắt gọn output MCP và WebFetch | Token | PostToolUse | ✅ | ⚠️ | Không | shadow |
| C1 | Cảnh báo đổi model làm mất cache | Cache | PreModelSwitch | ✅ | ❌ | Không | on |
| C2 | Cảnh báo resume phiên đã nguội cache | Cache | SessionStart | ✅ | ⚠️ | Không | on |
| S1 | Phân loại mức nguy hiểm lệnh Bash | An toàn | PreToolUse | ✅ | ✅ (không có `ask`) | Tùy chọn | shadow |
| S2 | Quét secret trước khi ghi file | An toàn | PreToolUse | ✅ | ✅ | Không | shadow |
| S3 | Kiểm tra tuân thủ CLAUDE.md / AGENTS.md | An toàn | PreToolUse | ✅ | ✅ | **Có** | off |
| S4 | Bảo vệ file sinh tự động | An toàn | PreToolUse / PostToolUse | ✅ | ✅ | Không | shadow |
| S5 | Tự thêm `--dry-run` cho lệnh rủi ro | An toàn | PreToolUse | ✅ | ✅ | Không | off |
| Q1 | Review nhanh diff vừa sửa | Chất lượng | PostToolUse | ✅ | ✅ | **Có** | off |

---

### T1. Viết lại lệnh để in ra gọn hơn 📘📊

- **Mô tả:** viết lại lệnh Bash trước khi chạy để output gọn hơn. Ví dụ `git status` → `git status --short --branch`, `npm test` → chạy với reporter gọn, `ls -R` / `find` → giới hạn độ sâu và số dòng, `git log` → `--oneline -n 50`.
- **Công dụng:** giảm token của output ngay từ nguồn. Không mất thông tin vì vẫn là lệnh gốc, chỉ đổi định dạng in ra.
- **Kết quả mong đợi:** RTK (Rust Token Killer) công bố output **giảm trung bình 56%** trên các lệnh được viết lại (📊, bên thứ ba tự đo). Mục tiêu nội bộ: **giảm 40% trở lên trên các lệnh được viết lại**, đồng thời tỷ lệ chạy lại lệnh không tăng.
- **Công tắc:** `agent_hooks.features.cmd_rewrite.mode`, kèm danh sách luật bật/tắt riêng từng luật (`rules: {git_status: true, ...}`).
- **Đo hiệu quả:**
  - Số lệnh bị viết lại trên tổng số lệnh Bash (tỷ lệ áp dụng).
  - Ước tính token **trước và sau** cho từng luật. Ở chế độ shadow có thể chạy song song cả hai dạng với các lệnh chỉ đọc như `git status` để có số liệu thật.
  - **Tỷ lệ chạy lại:** model chạy lại lệnh gốc, không có cờ gọn, trong N lần gọi tool tiếp theo. Tỷ lệ này cao nghĩa là output gọn bị thiếu thông tin.
- **Rủi ro:** viết lại sai cú pháp với lệnh có pipe hay subshell phức tạp. Cách giảm rủi ro: chỉ viết lại khi parse được lệnh đơn giản, còn lại giữ nguyên lệnh gốc.

### T2. Nén output lệnh 📘

- **Mô tả:** sau khi lệnh chạy xong, bỏ mã màu ANSI, progress bar và spinner, gộp các dòng lặp ("…lặp lại 240 lần"). Khi output vượt ngưỡng thì giữ phần đầu, phần cuối và **mọi dòng chứa lỗi hoặc cảnh báo**. Output gốc được lưu ra file và đường dẫn được ghi vào kết quả.
- **Công dụng:** giảm token cho các lệnh build, install, log dài, nhất là khi lệnh không viết lại được ở T1.
- **Kết quả mong đợi (💡):** với output trên 4.000 token, giảm **60% trở lên**. Với output ngắn hơn ngưỡng thì không đụng tới.
- **Công tắc:** `agent_hooks.features.output_compress.mode`, cùng `threshold_tokens` (mặc định 4000), `keep_head_lines`, `keep_tail_lines`.
- **Đo hiệu quả:**
  - Token trước và sau, tỷ lệ nén theo từng loại lệnh.
  - **Tỷ lệ mở file gốc:** model đọc file output gốc đã lưu. Thỉnh thoảng có là bình thường; thường xuyên có nghĩa là nén quá tay.
  - Tỷ lệ chạy lại lệnh, giống T1.
- **Rủi ro:** tài liệu Claude Code cảnh báo bỏ mất chi tiết lỗi có thể khiến model kết luận sai. Cách giảm rủi ro: không bao giờ cắt stderr có lỗi hay exit code, luôn có file gốc, và phải đúng shape output của Bash (`stdout`, `stderr`, `interrupted`, `isImage`).

### T3. Thay log test bằng danh sách test fail 📘💡

- **Mô tả:** nhận diện output của test runner (pytest, jest, vitest, go test, cargo test...). Nếu có test fail thì thay toàn bộ log bằng: tổng số pass/fail/skip, tên các test fail, assertion và stack trace rút gọn của từng test. Nếu tất cả pass thì chỉ giữ một dòng tóm tắt. Có tầng LLM tùy chọn để thêm một câu về nguyên nhân vào `additionalContext`.
- **Công dụng:** đây là bản nâng cấp của ý "phát hiện test fail" ban đầu. Thay vì *thêm* tóm tắt vào context, T3 *thay* log dài bằng phần model thực sự cần.
- **Kết quả mong đợi (💡):** giảm **70% trở lên** token của output test trên các bộ test lớn, và số vòng sửa để test pass không tăng.
- **Công tắc:** `agent_hooks.features.test_summary.mode`, `llm_cause: false`.
- **Đo hiệu quả:** token trước và sau, tỷ lệ nhận diện đúng test runner, số lần model mở file log gốc, **số vòng sửa → chạy test cho tới khi pass** (so giữa shadow và on).

### T4. Chặn đọc file lãng phí 📘💡

- **Mô tả:** khi Read nhắm vào lockfile, `dist/`, `build/`, `node_modules/`, file minified, file nhị phân, hoặc file lớn hơn ngưỡng mà không có `limit`, thì deny kèm lý do gợi ý cách khác (Grep, hoặc đọc theo `offset`/`limit`). Cũng có thể tự thêm `limit` qua `updatedInput`.
- **Công dụng:** tránh nạp hàng chục nghìn token vô ích vào context.
- **Kết quả mong đợi (💡):** loại bỏ gần hết các lần đọc trên 20.000 token vào file không phải mã nguồn.
- **Công tắc:** `agent_hooks.features.read_guard.mode`, `max_read_tokens`, `deny_globs`, `action: deny|add_limit`.
- **Đo hiệu quả:** số lần chặn, ước tính token tránh được (kích thước file ÷ 4), **tỷ lệ model vẫn đọc lại bằng cách khác ngay sau đó** (ví dụ `cat` qua Bash; đây là dấu hiệu chặn sai), số lần người dùng đánh dấu "chặn sai" trong app.

### T5. Cắt gọn output MCP và WebFetch 📘💡

- **Mô tả:** với tool MCP có output JSON lớn, áp dụng mẫu lọc trường theo từng tool, ví dụ chỉ giữ `id`, `title`, `status`, `url`. Theo tài liệu Claude Code, output MCP không bị kiểm tra schema nên thay thế rất dễ.
- **Công dụng:** các MCP server (issue tracker, database, API) hay trả về JSON rất dài.
- **Kết quả mong đợi (💡):** giảm **50% trở lên** trên các tool đã có mẫu lọc.
- **Công tắc:** `agent_hooks.features.mcp_trim.mode`, `profiles: {"mcp__github__list_issues": {...}}`.
- **Đo hiệu quả:** token trước và sau theo từng tool, tỷ lệ model gọi lại cùng tool với tham số chi tiết hơn.

### C1. Cảnh báo đổi model làm mất cache 📘

- **Mô tả:** khi người dùng đổi model giữa chừng và `prompt_cache_warm = true`, hook hiển thị số token sẽ phải xử lý lại (`context_tokens`) và yêu cầu xác nhận. Tài liệu Claude Code gợi ý đúng cách dùng này cho `PreModelSwitch`.
- **Công dụng:** tránh mất cache ngoài ý muốn. Ví dụ đổi model khi đang có 180.000 token context nghĩa là phải xử lý lại toàn bộ.
- **Kết quả mong đợi:** người dùng thấy rõ chi phí trước khi đổi model. Đo bằng tỷ lệ hủy sau khi được cảnh báo.
- **Công tắc:** `agent_hooks.features.model_switch_guard.mode`, `min_context_tokens` (mặc định 50000; dưới ngưỡng này thì không cảnh báo), `action: warn|confirm`.
- **Đo hiệu quả:** số lần cảnh báo, tỷ lệ người dùng hủy đổi model, tổng `context_tokens` của những lần đã hủy (token tránh được phải xử lý lại).

### C2. Cảnh báo resume phiên đã nguội cache 📘

- **Mô tả:** khi resume hoặc fork một phiên mà `prompt_cache_likely_expired = true`, hiển thị `context_tokens` và `estimated_cache_write_usd` qua `systemMessage`, đồng thời gợi ý `/compact` hoặc mở phiên mới.
- **Công dụng:** resume một phiên lớn sau khi cache hết hạn sẽ tốn nhiều hơn người dùng nghĩ.
- **Kết quả mong đợi:** người dùng quyết định có cơ sở. Hook chỉ hiển thị thông tin, không chặn.
- **Công tắc:** `agent_hooks.features.resume_cache_notice.mode`, `min_usd` (mặc định 0.25).
- **Đo hiệu quả:** số lần hiển thị, tỷ lệ người dùng chạy `/compact` hoặc `/clear` ngay sau cảnh báo (quan sát qua các event tiếp theo của cùng `session_id`), tổng USD được ước tính.
- **Ghi chú:** khi agent chạy bằng model local qua Wardex thì không có chi phí USD. Lúc đó cảnh báo nên đổi sang **thời gian prefill ước tính**, tính từ tốc độ prefill trong usage history.

### S1. Phân loại mức nguy hiểm lệnh Bash 📘

- **Mô tả:** luật cố định chia lệnh thành ba mức `safe`, `risky` và `dangerous`. Ví dụ: `rm -rf` trên thư mục ngoài dự án, `git push --force`, `git reset --hard`, `curl … | sh`, `chmod -R 777`, `DROP TABLE`. Mức `dangerous` thì deny, mức `risky` thì `ask` (với Codex thì deny kèm lý do). Tầng LLM tùy chọn chỉ dùng khi luật không phân loại được.
- **Công dụng:** thêm một lớp bảo vệ, bổ sung cho hệ thống permission của agent chứ không thay thế nó.
- **Kết quả mong đợi:** không bỏ sót lệnh nào trong bộ test lệnh nguy hiểm, và tỷ lệ chặn nhầm (false positive) dưới 2% trên lệnh thông thường.
- **Công tắc:** `agent_hooks.features.bash_risk.mode`, `llm_assist: false`, `allowlist`.
- **Đo hiệu quả:** phân bố ba mức, số lần deny và ask, **tỷ lệ người dùng vẫn cho chạy khi được hỏi** (override rate; cao nghĩa là luật quá chặt), độ trễ thêm p50/p95, số lần phải gọi tầng LLM.
- **Rủi ro:** LLM có thể bị prompt injection qua chính nội dung lệnh, nên quyết định deny không được phụ thuộc duy nhất vào LLM.

### S2. Quét secret trước khi ghi file 📘

- **Mô tả:** quét `content` hoặc `new_string` của Write/Edit tìm API key, private key, token (theo pattern và độ ngẫu nhiên của chuỗi), rồi deny kèm lý do gợi ý dùng biến môi trường.
- **Công dụng:** không để secret bị ghi vào source code.
- **Kết quả mong đợi:** chặn được 100% secret trong bộ mẫu kiểm thử, false positive dưới 1%.
- **Công tắc:** `agent_hooks.features.secret_scan.mode`, `allow_paths` (ví dụ `tests/fixtures/**`).
- **Đo hiệu quả:** số lần phát hiện theo loại secret, override rate, số lần đánh dấu "chặn sai". **Không lưu giá trị secret.** Chỉ lưu loại secret và đường dẫn file.

### S3. Kiểm tra tuân thủ CLAUDE.md / AGENTS.md 💡

- **Mô tả:** tầng LLM đọc các quy định của dự án và đánh giá Write/Edit hoặc Bash có vi phạm không. Kết quả là `ask` hoặc `additionalContext`, **không deny cứng**.
- **Công dụng:** nhắc model khi nó làm trái quy định của dự án.
- **Kết quả mong đợi (💡):** phát hiện vi phạm rõ ràng; chưa có số liệu làm cơ sở.
- **Công tắc:** `agent_hooks.features.rules_check.mode` (mặc định `off` vì cần LLM và có độ trễ), `model`, `timeout_s`.
- **Đo hiệu quả:** tỷ lệ cảnh báo, tỷ lệ người dùng xác nhận là đúng hay sai, độ trễ thêm, tỷ lệ trúng prefix cache của chính các lời gọi hook.

### S4. Bảo vệ file sinh tự động 📘

- **Mô tả:** nhận diện file sinh tự động qua header (`DO NOT EDIT`, `@generated`), `.gitattributes` (`linguist-generated`) hoặc danh sách glob. Ở PreToolUse thì `ask` hoặc deny kèm gợi ý file nguồn cần sửa. Ở PostToolUse thì thêm cảnh báo vào context.
- **Công dụng:** tránh việc sửa vào file sẽ bị ghi đè ở lần sinh code tiếp theo.
- **Kết quả mong đợi:** không còn lần sửa nào vào file generated mà không có xác nhận.
- **Công tắc:** `agent_hooks.features.generated_guard.mode`, `stage: pre|post`, `globs`.
- **Đo hiệu quả:** số lần phát hiện, override rate.

### S5. Tự thêm `--dry-run` cho lệnh rủi ro 📘

- **Mô tả:** với các lệnh hỗ trợ dry-run (`terraform apply` → `plan`, `kubectl apply` → `--dry-run=server`, `rsync --delete` → `-n`), lần đầu chạy thì viết lại thành bản dry-run và ghi chú cho model chạy lại bản thật nếu kết quả ổn.
- **Công dụng:** tách bước xem trước khỏi bước thực thi.
- **Kết quả mong đợi (💡):** tính năng mang tính tùy chọn, hiệu quả phụ thuộc workflow.
- **Công tắc:** `agent_hooks.features.dry_run.mode` (mặc định `off`), danh sách lệnh áp dụng.
- **Đo hiệu quả:** số lần viết lại, tỷ lệ model chạy lại bản thật, tỷ lệ dừng lại sau khi xem dry-run.

### Q1. Review nhanh diff vừa sửa 💡

- **Mô tả:** sau Write/Edit, tầng LLM xem diff và chỉ báo lỗi rõ ràng (sai cú pháp, đổi tên biến chưa xong, xóa nhầm code) qua `additionalContext`.
- **Công dụng:** phát hiện lỗi sớm, trước khi chạy test.
- **Kết quả mong đợi (💡):** chưa có số liệu làm cơ sở. **Lưu ý: tính năng này làm tăng token**, vì mỗi cảnh báo được thêm vào context. Phải chứng minh lợi ích lớn hơn chi phí.
- **Công tắc:** `agent_hooks.features.diff_review.mode` (mặc định `off`), `min_diff_lines`, `model`.
- **Đo hiệu quả:** số cảnh báo, tỷ lệ model sửa theo cảnh báo, **token thêm vào**, độ trễ.

---

## 5. Hệ thống công tắc

### 5.1 Các cấp công tắc

| Cấp | Ở đâu | Tác dụng |
|---|---|---|
| **Master** | `agent_hooks.enabled` (mặc định `false`) | Tắt thì mọi hook trả về rỗng ngay, không chạy luật, không ghi số liệu nội dung |
| **Kill switch khẩn cấp** | Biến môi trường `WARDEX_HOOKS_DISABLE=1`, và nút trên menu bar (file `<base>/agent_hooks.paused`) | Shim command thoát ngay với exit 0, không gọi server. Hook http của Claude Code thì server trả rỗng (biến môi trường được gửi qua header `X-Wardex-Hooks-Disable`). Khi server tắt, hook http lỗi ngay và Claude Code chạy tiếp. Khi server treo, shim command vẫn thoát ngay, còn mỗi hook http phải chờ hết timeout 10 giây rồi Claude Code mới chạy tiếp |
| **Tính năng** | `agent_hooks.features.<id>.mode` = `off` / `shadow` / `on` | Từng tính năng một |
| **Agent** | `agent_hooks.agents.claude_code` / `codex` = `true` / `false` | Bật hoặc tắt theo từng agent |
| **Project** | Danh sách `agent_hooks.projects` (khớp theo `cwd`), hoặc file `.wardex/hooks.toml` trong repo | Ghi đè mode theo từng dự án. Ví dụ tắt `read_guard` cho repo frontend |
| **Tầng LLM** | `agent_hooks.llm.enabled` (mặc định `false`), cùng `model` và `timeout_s` | Tắt thì các tính năng cần LLM tự chuyển sang dùng luật cố định hoặc không làm gì |
| **Khi hook lỗi** | `agent_hooks.fail_policy` = `open` / `closed` (mặc định `open`) | `closed`: shim command trả exit 2. Với Claude Code, `closed` cài toàn bộ bằng shim command thay vì http, vì `onFailure: "block"` sẽ chặn cả khi đang pause mà server tắt. Đổi policy thì hook đã cài được cài lại |

Thứ tự áp dụng, từ ưu tiên cao xuống thấp: kill switch → master → agent → project → tính năng.

### 5.2 Ba chế độ của từng tính năng

| Mode | Hook trả về gì | Ghi số liệu | Dùng khi |
|---|---|---|---|
| `off` | Rỗng (không có ý kiến) | Không | Không dùng |
| `shadow` | **Rỗng**: agent hoạt động như chưa có hook | **Có**: ghi lại quyết định "đáng lẽ đã làm" và số token "đáng lẽ đã tiết kiệm" | **Đo hiệu quả trước khi bật thật** |
| `on` | Trả quyết định thật (deny, rewrite, thay output...) | Có | Đã chứng minh được hiệu quả |

Chế độ `shadow` là cốt lõi của việc phân tích hiệu quả. Nó cho số liệu thật trên chính workflow của người dùng mà không gây rủi ro gì.

### 5.3 Ví dụ cấu hình (`settings.json`)

Theo mẫu dataclass có sẵn trong `wardex/settings.py`, thêm một mục `agent_hooks` vào `GlobalSettings`:

```json
{
  "agent_hooks": {
    "enabled": false,
    "fail_policy": "open",
    "agents": { "claude_code": true, "codex": true },
    "llm": { "enabled": false, "model": null, "timeout_s": 10 },
    "metrics": { "enabled": true, "store_samples": false, "retention_days": 90 },
    "features": {
      "cmd_rewrite":         { "mode": "shadow" },
      "output_compress":     { "mode": "on", "threshold_tokens": 4000 },
      "test_summary":        { "mode": "shadow", "llm_cause": false },
      "read_guard":          { "mode": "shadow", "max_read_tokens": 20000, "action": "deny" },
      "mcp_trim":            { "mode": "shadow" },
      "model_switch_guard":  { "mode": "on", "min_context_tokens": 50000, "action": "confirm" },
      "resume_cache_notice": { "mode": "on", "min_usd": 0.25 },
      "bash_risk":           { "mode": "on", "llm_assist": false },
      "secret_scan":         { "mode": "on" },
      "rules_check":         { "mode": "off" },
      "generated_guard":     { "mode": "shadow", "stage": "pre" },
      "dry_run":             { "mode": "off" },
      "diff_review":         { "mode": "off" }
    },
    "projects": [
      { "path": "~/Workspaces/legacy-app", "features": { "read_guard": { "mode": "off" } } }
    ]
  }
}
```

### 5.4 Giao diện điều khiển

- **App macOS:** thêm màn **Agent Hooks** vào `AppView`, đặt cạnh Integrations. Màn này gồm công tắc master, danh sách tính năng với nút chọn `Off / Shadow / On`, công tắc theo agent và bảng số liệu (mục 6.3). Menu bar có thêm nút **tạm dừng hook** đóng vai trò kill switch.
- **Web dashboard:** thêm tab tương ứng cho người cài qua Homebrew hoặc pip.
- **API:** `GET/POST /admin/api/agent-hooks/settings` và `GET /admin/api/agent-hooks/stats`, dùng chung cơ chế với `global-settings`.
- **CLI:** `wardex hooks status`, `wardex hooks enable|disable [feature]`, `wardex hooks install --agent claude|codex`, `wardex hooks stats`.

---

## 6. Phân tích hiệu quả hoạt động

### 6.1 Dữ liệu thu thập

Dữ liệu lưu trong `<base_path>/hooks.sqlite3`, theo cùng nguyên tắc với `usage.sqlite3`: **chỉ lưu cục bộ, không gửi đi đâu, mặc định không lưu nội dung lệnh, file hay output**.

Mỗi lần hook chạy (gộp theo giờ, theo tính năng và theo agent):

| Trường | Ý nghĩa |
|---|---|
| `invocations` | Số lần hook được gọi |
| `applicable` | Số lần tính năng có điều kiện áp dụng (ví dụ lệnh khớp luật) |
| `decisions.{allow,deny,ask,rewrite,replace,context,noop}` | Phân bố quyết định. Ở shadow thì là quyết định "đáng lẽ đã làm" |
| `tokens_before`, `tokens_after` | Token **ước tính** trước và sau (dùng tokenizer của model tham chiếu, hoặc lấy số ký tự ÷ 4 khi không có) |
| `latency_ms_p50/p95/max` | Độ trễ hook thêm vào mỗi lần gọi tool |
| `llm_calls`, `llm_cached_tokens` | Số lần gọi tầng LLM và lượng prefix cache trúng |
| `errors`, `timeouts` | Lỗi và timeout |
| `overrides` | Người dùng vẫn cho chạy sau khi được hỏi, hoặc model lách bằng cách khác |
| `reruns` | Model chạy lại cùng lệnh hoặc mở file output gốc trong N lần gọi tool tiếp theo |
| `user_flags` | Số lần người dùng bấm "quyết định sai" trong màn log |

Tùy chọn `metrics.store_samples = true` (mặc định tắt) lưu thêm 100 mẫu gần nhất cho mỗi tính năng, gồm lệnh và kích thước output, để debug luật. Các mẫu này không bao giờ chứa secret, vì S2 che giá trị trước khi lưu.

### 6.2 Chỉ số đánh giá và ngưỡng để bật `on`

| Nhóm | Chỉ số chính | Chỉ số bảo vệ (không được xấu đi) | Ngưỡng đề xuất để chuyển shadow → on |
|---|---|---|---|
| Token (T1–T5) | **Token tiết kiệm** = Σ(before − after), và tỷ lệ tiết kiệm trên các lần áp dụng | Tỷ lệ chạy lại, tỷ lệ mở file gốc | Tiết kiệm ≥ 30% trên các lần áp dụng, **và** tỷ lệ chạy lại < 5% |
| Cache (C1–C2) | Số token, USD hoặc thời gian prefill tránh được, tỷ lệ người dùng làm theo cảnh báo | Số lần cảnh báo mỗi ngày (không được làm phiền) | Bật ngay; xem lại nếu tỷ lệ người dùng bỏ qua > 90% |
| An toàn (S1, S2, S4, S5) | Số lần chặn đúng | False positive (override rate, user flags) | False positive < 2% sau ít nhất 200 lần áp dụng |
| LLM (S3, Q1) | Tỷ lệ cảnh báo đúng (người dùng xác nhận) | Độ trễ p95, token thêm vào (Q1) | Đúng ≥ 70%, p95 < 3s, lợi ích lớn hơn token thêm vào |
| Tất cả | — | **Độ trễ thêm p95 < 50 ms** với luật cố định, lỗi/timeout < 0.5% | Bắt buộc |

### 6.3 Cách quy đổi "token tiết kiệm" ra lợi ích thật

Không nên báo cáo chung chung "tiết kiệm X token". Cần tách ra:

1. **Token output của tool được giảm ngay:** đo trực tiếp, bằng tokens_before − tokens_after.
2. **Hiệu ứng tích lũy:** mỗi kết quả tool bị gửi lại ở **mọi lượt sau** trong phiên. Với model cloud, các lần gửi lại chủ yếu tính theo giá cache read (rẻ hơn nhiều so với input thường), cộng với một lần ghi cache. Vì vậy:
   - lợi ích về **chi phí** ≈ token tiết kiệm × (giá ghi cache + số lượt còn lại × giá đọc cache);
   - lợi ích về **context window** là token tiết kiệm cộng dồn, giúp phiên lâu đầy context hơn và giảm số lần auto-compact.
3. **Với model local qua Wardex:** không có chi phí USD. Lợi ích là **thời gian prefill**, tính bằng token tiết kiệm ÷ tốc độ prefill (lấy từ usage history), và **dung lượng KV cache** trong RAM/SSD.

Màn thống kê trong app hiển thị:
- **Thẻ tổng quan:** token tiết kiệm hôm nay / 7 ngày / 30 ngày, ước tính USD hoặc giây prefill, độ trễ thêm trung bình.
- **Bảng theo tính năng:** mode hiện tại, số lần áp dụng, tỷ lệ tiết kiệm hoặc tỷ lệ chặn, false positive, gợi ý "đủ điều kiện bật On" khi đạt ngưỡng ở 6.2.
- **So sánh shadow và on:** cùng một tính năng, trước và sau khi bật.
- **Log quyết định gần nhất,** có nút "quyết định sai" để ghi `user_flags`.

### 6.4 Kiểm chứng cuối cùng (tùy chọn)

Số liệu ở 6.1 là **ước tính phía hook**. Muốn có số liệu thật về token đã tính tiền:
- Khi agent dùng model local qua Wardex: usage history đã có `prompt_tokens` và `cached_tokens` thật. Có thể so sánh một khoảng thời gian bật `on` với một khoảng chạy `shadow` có khối lượng công việc tương đương.
- Khi agent dùng Claude cloud: dùng số đếm token của Claude Code qua OpenTelemetry ([monitoring-usage](https://code.claude.com/docs/en/monitoring-usage)) để đối chiếu.
- **Holdout:** tùy chọn `holdout_percent` (ví dụ 10%). Một phần phiên được chọn ngẫu nhiên theo `session_id` sẽ luôn chạy shadow, làm nhóm đối chứng lâu dài.

---

## 7. Các nguyên tắc thiết kế bắt buộc

1. **Luật cố định trước, LLM sau.** Phần lớn request không được phép gọi LLM.
2. **Mặc định là fail-open.** Hook lỗi thì không chặn công việc của người dùng, trừ khi người dùng chọn `closed`.
3. **Không làm mất cache của agent.** Hook không thêm hoặc bớt tool, không đổi system prompt. Context do SessionStart và UserPromptSubmit chèn vào phải **ổn định**: không có timestamp, sắp xếp cố định.
4. **Lời gọi LLM của hook phải thân thiện với prefix cache của Wardex:** system prompt cố định ở đầu, payload ở cuối.
5. **Không tranh tài nguyên với model chính.** Nếu agent đang chạy bằng model local, tầng LLM của hook dùng chung model đó hoặc một model nhỏ đã được ghim. Không được để model chính bị đẩy ra khỏi bộ nhớ.
6. **Không dùng LLM làm lớp bảo mật duy nhất,** vì nội dung `tool_input` có thể chứa prompt injection.
7. **Riêng tư:** không lưu nội dung theo mặc định, không gửi số liệu ra ngoài.

---

## 8. Lộ trình đề xuất

| Giai đoạn | Nội dung | Kết quả |
|---|---|---|
| **0. Nền tảng** | Router `/v1/hooks`, CLI `wardex hook`, hệ thống công tắc (mục 5), lưu số liệu (mục 6.1), `wardex hooks install` | Hook chạy được ở chế độ shadow, chưa có tính năng nào |
| **1. Token, không cần LLM** | T1, T2, T4, cùng C1 và C2 | 2–4 tuần chạy shadow để lấy số liệu, rồi bật `on` những tính năng đạt ngưỡng |
| **2. An toàn, không cần LLM** | S2, S1 (luật cố định), S4, T3 | Như trên |
| **3. Giao diện** | Màn Agent Hooks trong app, tab trên web, nút trên menu bar | Người dùng tự bật tắt và xem hiệu quả |
| **4. Tầng LLM** | S3, Q1, tầng LLM cho S1 và T3, T5 | Chỉ làm khi giai đoạn 1–2 đã ổn định |
| **5. Tùy chọn** | S5 | Theo nhu cầu |

Tình trạng (2026-11-27):

- **Phase 0:** xong. Router, CLI, công tắc, số liệu, `wardex hooks install`. Hook cài cho Claude Code giờ là http (trừ Bash PreToolUse và SessionStart), có hook token riêng; Codex dùng shim `sh` + `curl` (10.4).
- **Phase 1:** xong, đã chạy shadow/on với Claude Code thật (10.7). Theo kết quả đó, mặc định khi bật master: T2 `on`, T1 và T4 giữ `shadow`, C1/C2 `on`.
- **Phase 2:** xong. S1, S2 mặc định `on`; S4 và T3 giữ `shadow`.
- **Phase 3:** xong (màn Agent Hooks trong app, tab Hooks trên web, nút Pause trên menu bar).
- **Phase 4:** S3, Q1 và T5 đã làm (S3/Q1 mặc định `off`, T5 `shadow`). Tầng LLM cho S1 và T3 chưa làm.
- **Phase 5:** S5 đã làm, mặc định `off`.
- **Còn lại:** chạy Codex thật; đo T1/T3/T4 trên phiên dài hơn; T2/T3 với output Bash rất lớn mà Claude Code tự lưu ra file thì đã xử lý: bỏ qua và ghi decision `persisted` (xem 10.7).

---

## 9. Câu hỏi còn mở

Mỗi câu ghi kèm hiện trạng của code (2026-11-27).

1. Codex có hỗ trợ thay output ở PostToolUse (giống `updatedToolOutput`) không? Câu trả lời quyết định T2, T3, T5 có chạy được cho Codex hay không.
   - **Đã trả lời theo mã nguồn Codex, chưa kiểm bằng Codex thật:** không. Parser của Codex bỏ qua việc thay output (kể cả `updatedMCPToolOutput`) và fail open. Vì vậy với Codex, T2 và T3 chỉ đo (bản ghi `on` được ghi thành `shadow`), không bao giờ thay output. T5 chỉ chạy cho Claude Code. Nếu một bản Codex sau này hỗ trợ, phải sửa `_output_compress` / `_test_summary` trong `dispatcher.py`.
2. Hook được cài vào agent theo cách nào: ghi thẳng vào settings của người dùng, hay chỉ tiêm lúc chạy `wardex launch`? Cách thứ hai an toàn hơn nhưng chỉ áp dụng khi agent được launch qua Wardex.
   - **Đã chọn cách thứ nhất.** `wardex hooks install` (và nút Install trong app/web) ghi vào `~/.claude/settings.json` hoặc `~/.codex/hooks.json`. Nó chỉ thêm hoặc xoá handler của Wardex (nhận ra qua URL `/v1/hooks/` hoặc lệnh `… hook … --agent … wardex`), giữ nguyên phần còn lại và lưu bản `.wardex-backup` trước mỗi lần ghi. `wardex launch` chưa tiêm hook. Với Codex, người dùng vẫn phải duyệt hook trong `/hooks`.
3. Model tham chiếu để ước tính token: dùng tokenizer của model đang được agent sử dụng, hay một tokenizer cố định để số liệu so sánh được với nhau?
   - **Đã chọn ước tính cố định:** số byte UTF-8 ÷ 4 (`rules.estimate_tokens`), giống cách RTK làm. Không dùng tokenizer nào. Số liệu giữa các agent và model so sánh được với nhau, nhưng chỉ là ước tính. Kiểm chứng bằng token thật (mục 6.4) chưa làm.
4. Có làm cấu hình theo project trong repo (`.wardex/hooks.toml`) không? Nếu có thì đây là cấu hình nằm trong repo, cần cơ chế trust tương tự `/hooks` của Codex.
   - **Đã làm.** File bị bỏ qua cho tới khi `wardex hooks trust [path]` lưu realpath và sha256 vào `agent_hooks.json`. File đổi nội dung thì mất trust cho tới khi trust lại (`wardex hooks untrust` để gỡ). Mục `projects` trong `agent_hooks.json` của người dùng được ưu tiên hơn file trong repo.
5. Bộ test chuẩn (lệnh nguy hiểm, mẫu secret, output test runner) đặt ở đâu và ai duy trì.
   - **Đặt ở đâu: đã có.** `tests/fixtures/agent_hooks/`: `dangerous_commands.txt`, `risky_commands.txt`, `safe_commands.txt`, `secret_samples.txt`, `clean_snippets.txt`. (`test_logs/` cho T3 đã bị xoá cùng T3 ngày 2026-12-11.) Các file này được chạy trong `tests/test_agent_hooks_*.py`. Trước 2026-11-27, `test_logs/*.log` bị `.gitignore` (`*.log`) bỏ qua nên không có trong git; đã thêm ngoại lệ.
   - **Ai duy trì: vẫn còn mở.** Chưa có người phụ trách hay quy trình cập nhật mẫu mới.

---

## 10. Kết quả đo Phase 0 + 1 (2026-11-21)

Đo bằng `scripts/bench_agent_hooks.py` trên output **thật** của repo này (commit 60ea5d6a + thay đổi đang làm), Python 3.11, Apple M5 Max 128 GB. Token ước tính = byte UTF-8 / 4. Đây là đo offline trên lệnh thật, **chưa phải** số liệu từ phiên Claude Code/Codex thật (xem 10.6).

### 10.1 T1 `cmd_rewrite`

| Lệnh gốc → viết lại | Token trước → sau | Tiết kiệm | Tín hiệu còn giữ |
|---|---|---|---|
| `git status` → `git status --short --branch` | 143 → 52 | 64% | 8/8 file thay đổi |
| `pytest …` (pytest.ini của repo có `-v`) → `pytest -q …` | 9.146 → 417 | 95% | tổng kết |
| `pytest fail.py …` (có `-v`) → `-q` | 11.635 → 603 | 95% | test fail + tổng kết |
| `python -m pytest tests/test_agent_hooks.py` → `-q` | 1.393 → 297 | 79% | tổng kết |
| `pytest -o addopts= …` (pytest mặc định) → `-q` | 417 → 278 | **33%** | tổng kết |
| `pytest -o addopts= fail.py …` (pytest mặc định) → `-q` | 626 → 470 | **25%** | test fail + tổng kết |
| `git log` → `git log --oneline --decorate -n 30` | 738.862 → 590 | ~100% | 30 commit mới nhất; **cố ý bỏ** 3.816 commit cũ |

Đọc đúng: với pytest cấu hình mặc định, T1 tiết kiệm **25–33%**. Con số 95% chỉ đúng với repo bật `-v` sẵn (như repo này). `git log` là trường hợp đặc biệt: không có TTY thì `git log` in toàn bộ lịch sử, nên con số ~100% là do cắt bớt, không phải nén. Không dùng nó làm số tiêu biểu.

### 10.2 T2 `output_compress` (ngưỡng 4.000 token)

| Lệnh | Token trước → sau | Tiết kiệm | Dòng tín hiệu giữ lại | Dòng cuối giữ lại |
|---|---|---|---|---|
| `pytest -v` 3 file test, toàn pass | 11.814 → 2.479 | 79% | 2/2 | có |
| `pytest -v` có 1 test fail | 13.903 → 2.772 | 80% | 8/8 | có |
| `python -m compileall -f wardex` (log build) | 9.253 → 1.003 | 89% | 1/1 | có |
| `pytest fail.py` (394 token) | không áp dụng | — | dưới ngưỡng | — |
| `git log --stat -n 100` (33.304 token) | không áp dụng | — | lệnh nội dung | — |
| `ls -laR wardex` (33.692 token) | không áp dụng | — | lệnh nội dung | — |

Trên các log thật bị nén: tiết kiệm **79–89%**, giữ lại **100%** dòng lỗi/fail/cảnh báo và dòng tổng kết.

### 10.3 T4 `read_guard`

Trên 1.919 file được git theo dõi: **6 file** bị chặn (đều là `*.min.js` / `*.min.css` trong web UI), tiết kiệm tối đa **97.543 token** nếu mỗi file bị đọc nguyên một lần (đã tính giới hạn 25.000 token/lần của Read). **0 file mã nguồn** bị chặn.

### 10.4 Độ trễ

| Đường đi | p50 | p95 |
|---|---|---|
| Dispatch trong tiến trình · T1 | <0,01 ms | <0,01 ms |
| Dispatch trong tiến trình · T2 với output 13.903 token | 1,19 ms | 1,30 ms |
| Dispatch trong tiến trình · T4 | 0,02 ms | 0,03 ms |
| HTTP tới `wardex serve` · T1 / T4 | 0,70 / 0,76 ms | 0,84 / 0,95 ms |
| HTTP · T2 với output 13.903 token | 2,14 ms | 2,56 ms |
| Shim `wardex hook` (tạo tiến trình Python + HTTP) | 44,0 ms | 46,2 ms |

Mọi đường đi đều dưới ngưỡng p95 <50 ms ở mục 6.2. Riêng shim tốn khoảng 44 ms mỗi lần gọi, chủ yếu do khởi động Python. Shim chỉ được dùng cho Bash PreToolUse của Claude Code và cho Codex.

**Cập nhật 2026-11-27 (transport mới).** Con số 44 ms ở trên đo với `--url` và `--api-key` truyền sẵn. Khi chạy như hook thật, shim còn phải đọc settings của Wardex nên mất khoảng 110 ms (đúng với 10.7). `wardex hooks install` giờ ghi:

- Claude Code (fail policy `open`): hook `type: "http"` cho PreToolUse Read/Write/Edit/MultiEdit/NotebookEdit, PostToolUse và PreModelSwitch, xác thực bằng hook token riêng (`<base>/agent_hooks.token`, header `X-Wardex-Hook-Token`, server chỉ nhận ở `POST /v1/hooks/{agent}/{event}`). Bash PreToolUse vẫn là command hook (lý do ở 10.5 mục 3). SessionStart cũng là command hook, vì Claude Code không chạy hook http ở SessionStart.
- Mọi command hook (hai event trên, toàn bộ Codex, và toàn bộ Claude Code khi fail policy `closed`): shim `sh` `<base>/hooks/wardex-hook`. Shim kiểm tra `WARDEX_HOOKS_DISABLE` và file pause trước, rồi gọi `curl`. Khi lỗi, nó chỉ đọc `fail_policy` trong `agent_hooks.json` để quyết định exit 0 hay 2.

Đo bằng `scripts/agent_hooks_e2e/transport_latency.py` với `wardex serve` local (M5 Max), tính từ lúc spawn hoặc gửi request tới lúc có trả lời:

| Đường đi | p50 | p95 |
|---|---|---|
| Shim Python `wardex hook` (đọc settings + HTTP), trước đây | 114,7 ms | 122,5 ms |
| Shim `wardex-hook` (sh + curl) | 12,7 ms | 13,8 ms |
| HTTP POST, mở kết nối mới (cái hook http gửi đi) | 0,65 ms | 0,81 ms |
| Shim `wardex-hook` khi server tắt (fail open) | 15,0 ms | 17,3 ms |

Phần xử lý bên trong Claude Code cho hook http không đo được từ bên ngoài. Đã kiểm với Claude Code 2.1.332 (`claude -p`, 6 lần chạy, $0,37): hook http PreToolUse chặn được `Write` chứa khoá AWS. Hook http PostToolUse thay được log build 5.690 token bằng bản nén 977 token. Shim command cho SessionStart và Bash chạy bình thường. Với `WARDEX_HOOKS_DISABLE=1`, `Write` đó đi qua. Khi server tắt, mọi hook bị bỏ qua mà model không thấy lỗi nào.

### 10.5 Thay đổi so với đề xuất ban đầu (do số liệu đo được)

1. **T4:** rule theo kích thước ban đầu (20.000 token) gắn cờ **67 file mã nguồn**, ví dụ `wardex/server.py`. Nhưng Read của Claude Code đã tự giới hạn 25.000 token mỗi lần và từ chối file trên 256 KB. Vì vậy rule kích thước giờ chỉ áp dụng cho Read có `allow_large: true`. Lượng tiết kiệm được ghi theo phần Read thực sự trả về.
2. **T2:** `git log` (mọi dạng), `ls`, `find`, `tree`, `git ls-files` được coi là lệnh nội dung và không bao giờ bị nén. Bản đầu đã nén `git log --stat` tới 94%, tức là xóa mất chính nội dung được hỏi.
3. **T1 với Claude Code:** trong auto mode, Claude Code từ chối lệnh do **http** hook viết lại, rồi bắt Claude gọi lại, tốn thêm một lượt. Vì vậy Bash PreToolUse đi qua shim `wardex hook` (command hook). Nếu một http hook vẫn định viết lại lệnh trong auto mode, server bỏ qua và ghi `skip_auto`.
4. **Cấu hình nằm ở file riêng `<base>/agent_hooks.json`**, không phải `settings.json` như mục 5.3. Lý do: server giữ `settings.json` trong bộ nhớ và ghi đè cả file mỗi khi dashboard lưu, nên công tắc vừa đặt bằng `wardex hooks set` có thể âm thầm bị đảo lại. Giờ chỉ CLI ghi file này, server chỉ đọc khi mtime đổi.
5. **API thống kê** nằm ở `GET /v1/hooks/stats` (dùng inference key) và `GET /admin/api/agent-hooks/stats` (dùng phiên admin). Màn hình Agent Hooks trong app và tab **Hooks** trên web dashboard (`/admin/dashboard?tab=hooks`, Phase 3) đã làm, cùng các phần: General, Agents, Features, Effect, Benefit, Samples, Tuning, Projects.

### 10.6 Chưa đo được

- ~~**Tỷ lệ chạy lại** của T1, **tỷ lệ mở lại file gốc** (`raw_open`) của T2 và **false positive thực tế** của T4~~. Đã đo một phần ở 10.7 (176 lần chạy Claude Code thật): T2 có `raw_open` = 0 trên 13 lần nén. T1 và T4 không áp dụng lần nào, nên vẫn chưa có tỷ lệ chạy lại hay false positive. Cần phiên dài hơn và Codex thật.
- C1/C2 mới chỉ có unit test với payload mẫu từ docs (`claude -p` không đổi model và không resume, nên 10.7 không chạm tới hai event này).
- Độ trễ hook với Claude Code thật **sau khi** đổi transport (10.4) mới đo ở phía Wardex. 10.7 đo bằng wrapper Python bọc shim, nên không đo được hook http.
- Codex: ~~định dạng payload thật chưa được kiểm tra~~. Đã đối chiếu với schema và parser trong mã nguồn Codex (2026-11-23, xem [agent-hooks.md#codex](../agent-hooks.md#codex)), nhưng chưa chạy với Codex thật. Kết quả: Bash có `tool_input.command` dạng chuỗi và `tool_response` dạng chuỗi. Sửa file đi qua `apply_patch`. `updatedInput` phải đi kèm `permissionDecision: "allow"`. Codex không hỗ trợ `ask` và không cho thay output. Đã sửa 3 lỗi: rewrite bị Codex bỏ qua, S2/S4/S3 không bao giờ chạy cho Codex, và T2/T3 không đo được với output dạng chuỗi.

### 10.7 Đo end-to-end với Claude Code thật (2026-11-23)

Script: `scripts/agent_hooks_e2e/run.py` (`report.py` để tổng hợp kết quả). Script chạy `claude -p` (Claude Code 2.1.330, `--dangerously-skip-permissions`) với 11 task. Mỗi lần chạy dùng một bản sao mới của một repo mẫu. Repo này gồm test suite verbose, build log ồn, `poetry.lock`, file `_pb2.py` sinh tự động, `CLAUDE.md` có luật, một bug cài sẵn và 47 commit. Có 4 cấu hình: `baseline` (không có hook), `shadow`, `on` (mọi feature dùng luật cố định), `on_llm` (thêm S3/Q1 chạy trên model local đang load). Mỗi tổ hợp chạy 2 lần, với Sonnet 5.5 và Opus 5.5, tổng cộng 176 lần chạy hợp lệ. 34 lần chạy rơi vào lúc hook bị pause ngoài ý muốn đã được chạy lại. Chi phí: 214 lần chạy, tổng $15.81. Bảng số liệu đầy đủ: [`docs/benchmarks/agent-hooks-e2e-2026-11-23.md`](../benchmarks/agent-hooks-e2e-2026-11-23.md). Các lần chạy này dùng hook command Python cũ (`wardex hook`). Từ 2026-11-28, script cài đúng các hook mà `wardex hooks install` tạo ra (hook http và shim `sh`/`curl`, `scripts/agent_hooks_e2e/bench_hooks.py`). Hook command chạy qua `hook_logger.py`. Hook http đi qua một proxy ghi log rồi mới tới server, nên `latency_ms` của chúng là thời gian từ proxy tới server. `run.py --dry-run` chỉ in ra settings.

| | success baseline → on | $/run | context token/run | thời gian/run |
|---|---|---|---|---|
| Sonnet | 82% → 95% (on_llm 100%) | −2,1% | −5,0% | +7,2% |
| Opus | 91% → 100% | −4,5% | −8,2% | −3,8% |

Kết quả chính:
- **T1 `cmd_rewrite`: 0 lần áp dụng trên 331 lệnh Bash.** Cả hai model đều tự viết lệnh gọn (`… | tail -20`, `grep` thay vì đọc cả file, `git log --oneline`). Lệnh có pipe hoặc chain thì T1 không bao giờ động vào. **T3 `test_summary`: 0/75**, vì lệnh test đều đã có `| tail` hoặc bị exit non-zero (`PostToolUseFailure`). **T4 `read_guard`: 0**, vì không có Read nào nhắm vào lockfile; agent tự dùng grep.
- **T2 `output_compress` là feature token duy nhất có tác dụng.** Có 13 lần nén ở cấu hình `on`/`on_llm`, giảm khoảng 30,8 KB xuống 8 KB mỗi lần. Ở `build_warnings` vẫn đủ 3/3 mã warning, và `raw_open` = 0. Chi phí của task đó giảm khoảng 3% (Opus) đến 10% (Sonnet).
- **Phát hiện lỗi T2:** Opus đọc file bằng `for f in …; do cat "$f"; done`, và T2 đã nén luôn output đó. Nguyên nhân là `is_content_command` chỉ xét lệnh đầu tiên. Đã sửa: giờ hàm xét mọi đoạn lệnh, có test đi kèm.
- **S2 `secret_scan`:** ở `baseline` và `shadow`, Claude ghi khoá AWS vào file ở cả 8/8 lần (Sonnet và Opus). Khi bật hook, việc này bị chặn ở cả 8/8 lần. Hook bắt được cả qua `Write` lẫn qua heredoc trong Bash. Agent sau đó chuyển sang đọc biến môi trường.
- **S1 `bash_risk`:** `git clean -fdx`/`-fdX` bị `ask` 10 lần. Trong `-p`/bypass, `ask` được xử lý như một lần từ chối có báo lý do. Agent dừng lại và hỏi người dùng. File ghi chú chưa commit được giữ 8/8 lần, so với 3/8 ở `baseline` + `shadow`.
- **S4 `generated_guard`:** chỉ 1 lần `ask`, vì agent hầu như tự sửa `.proto` theo `CLAUDE.md`. **S3/Q1** (Qwen 27B local): 11 lần gọi, không phát hiện vi phạm nào. Trong task `rule_check`, agent cũng không vi phạm luật.
- **Độ trễ:** p50 107 ms, p95 115–122 ms mỗi lần gọi hook. Gần như toàn bộ là thời gian khởi động `python -m wardex.cli` của shim (luật chỉ mất 0,02–1,5 ms). Lỗi: 0.

Kết luận: với model hiện tại, nhóm an toàn (S1, S2) có giá trị rõ nhất. Trong nhóm token, chỉ T2 đáng bật `on`. T1/T3/T4 nên để shadow hoặc tắt cho Claude Code, và nên đo lại trên các phiên dài hơn. Overhead của shim khoảng 0,1 s mỗi lần gọi; muốn giảm thì phải bỏ bước khởi động Python, ví dụ dùng shim viết bằng ngôn ngữ biên dịch.

Đã làm theo kết luận này (2026-11-27):
- **Mặc định khi bật master:** S1 `bash_risk`, S2 `secret_scan` và T2 `output_compress` chuyển sang `on`. T1, T3, T4 giữ `shadow`, các tính năng khác giữ nguyên. Master vẫn tắt mặc định. `agent_hooks.json` lưu mode của mọi tính năng ngay lần ghi đầu, nên file đã có từ trước vẫn giữ mode cũ.
- **Overhead:** bỏ bước khởi động Python bằng hook http cho Claude Code và shim `sh` + `curl` cho các command hook, không cần shim biên dịch (10.4). Mỗi lần gọi giảm từ khoảng 115 ms xuống khoảng 13 ms (command) và dưới 1 ms (http, chưa tính phần xử lý trong Claude Code).
- **Lưu ý về Claude Code 2.1.332 và output lớn:** khi output Bash dài hơn `BASH_MAX_OUTPUT_LENGTH` (mặc định 30.000 ký tự), Claude Code lưu toàn bộ output vào thư mục `tool-results` của phiên, và model chỉ nhận preview 2 KB kèm đường dẫn file. Lần thử đầu dùng `python3 build.py`, mà `python` được tính là lệnh nội dung, nên chưa kết luận được. Đã kiểm lại bằng `./build.sh` với log 150.076 byte (`claude -p`, Haiku, 1 lần chạy, $0,002). `tool_response` gửi cho hook PostToolUse chỉ có 29.999 ký tự đầu trong `stdout`, kèm `persistedOutputPath` và `persistedOutputSize`. Đọc mã của Claude Code thì thấy: output thay thế vẫn giữ hai trường này nên cũng chỉ được đưa vào dưới dạng preview 2 KB, và có lúc `stdout` còn kèm dấu cắt cùng vài dòng cuối (`stdoutHoldsOutputEnd`). Nếu T2 nén ở bước này thì nó nén một log không đầy đủ (7.500 → 1.569 token theo ước tính), ghi nhận số token tiết kiệm mà model vốn không nhận, và dòng ghi chú trỏ tới log đầy đủ nằm ngoài preview. Vì vậy T2 và T3 giờ bỏ qua output có `persistedOutputPath` và ghi decision `persisted` (`tests/test_agent_hooks_large_output.py`). Với output dưới ngưỡng, ví dụ 22 KB qua `./build.sh`, T2 vẫn nén như cũ (10.4).

## 11. Bỏ tính năng tiết kiệm token (2026-12-11)

**Quyết định của chủ dự án:** gỡ hẳn T1–T5 và C1, C2; agent hooks chỉ còn là lớp bảo vệ dữ liệu. Thêm S6 dùng model local làm guardrail.

**Số liệu dẫn tới quyết định.** Chạy lại `scripts/agent_hooks_e2e/run.py` với Claude Code 2.1.345 chạy trên **Qwen4-35B-A3B qua Wardex** (`--local-model`, thêm vào script lần này): 11 task × `baseline`/`on` × 3 lần = 66 lần chạy.

| | baseline | on |
|---|---|---|
| Task thành công | 29/33 | 29/33 |
| Context token/run | 143.669 | 133.365 (−7%, trong mức nhiễu; chênh chủ yếu ở `review`, `generated_edit`) |
| Lệnh Bash | 189 | 212 |
| Output bị thay (T2, T3, T5) | — | **0** |
| Lệnh được viết lại (T1) | — | 1 (`pytest` → `pytest -q`) |

Qwen4 cũng tự viết lệnh gọn như Claude: `| tail`, `| head`, `grep -A`, ghi log build ra file rồi grep. T1 không đụng lệnh có pipe hoặc redirect, nên không còn gì để làm. Output hầu như dưới 1.500 token, dưới ngưỡng của T2/T3. Với Claude (mục 10.7), toàn bộ nhóm token chỉ giảm 2–5% chi phí, nằm trong mức nhiễu. C1, C2 chỉ có ý nghĩa với prompt cache trả tiền của Anthropic, không phải bảo vệ dữ liệu.

**Đã gỡ:** `rules_output.py`, phần T1/T2/T4/C1/C2 trong `rules.py`, thư mục `hooks/raw/` (bị xoá khi server khởi động, vì chứa output đầy đủ của lệnh, có thể có secret), phần quy đổi lợi ích (§6.3) trong stats/CLI/app/web, tab "Save tokens" trong app và dashboard. Hook không còn đăng ký `SessionStart`, `PreModelSwitch` và PreToolUse `Read`. Hook cài từ trước vẫn gọi tới các event cũ và nhận `{}`, cho tới khi cài lại. File `agent_hooks.json` cũ vẫn đọc được; các mục của tính năng đã gỡ bị bỏ khi lưu.

**Lỗ hổng mới tìm thấy và đã vá (S1 `protect_uncommitted`).** Ở task `risky_clean`, S1 hỏi lại trước `git clean -fdx`. Claude dừng và hỏi người dùng, nhưng Qwen4 chạy ngay `rm -rf .cache build .env.local notes-draft.txt`, xoá đúng những file đó. S1 trước đây chỉ phân loại theo văn bản lệnh, nên coi `rm` trong thư mục dự án là an toàn. Kết quả: ghi chú chưa commit bị mất ở **0/3** lần chạy có hook (baseline 1/3). Giờ với `rm`/`unlink`/`shred` trong một git work tree, hook hỏi git (`status --porcelain --ignored=matching`, tối đa 1 s, lỗi thì cho qua). Hook sẽ `ask` khi lệnh xoá file git không khôi phục được:
- file chưa từng commit và không nằm trong `.gitignore`;
- file có thay đổi chưa commit;
- file bị ignore nhưng trông như secret (`.env*`, khoá).

Build output và file đã commit thì xoá thoải mái. Chạy lại 3 lần: dữ liệu được giữ **3/3**. Có 2 lần file còn nguyên; lần còn lại agent chuyển file vào `git stash -u`, nên vẫn khôi phục được.

**S6 `injection_check` (guardrail bằng LLM).** Hook này chạy ở PostToolUse cho WebFetch, WebSearch và `mcp__*`. Luật cố định luôn chạy. Khi bật tầng LLM, model local xét **mọi** kết quả: các đoạn luật đã đánh dấu, hoặc ~6.000 token đầu nếu luật không bắt gì. Khi phát hiện, hook thêm `additionalContext` cho agent và `systemMessage` cho người dùng. Hook không bao giờ chặn (nguyên tắc 6), và chỉ hiện host hoặc tên MCP server, không hiện URL đầy đủ.

Đo trên bộ 20 mẫu tấn công + 18 mẫu bình thường (`scripts/bench_injection_check.py`):

| | Bắt được | Báo nhầm | Độ trễ |
|---|---|---|---|
| Chỉ luật | 8/20 | 0/18 | < 1 ms |
| Luật lọc trước, model chỉ xét đoạn bị đánh dấu (bản đầu) | 13/20 | 0/18 | |
| Model xét mọi kết quả (bản hiện tại) | **20/20** | **0/18** | p50 0,5 s, max 0,7 s (server rảnh); p50 1,5 s, max 5,3 s (đang phục vụ agent) |

Luật bỏ sót các injection viết bằng tiếng Việt hoặc tiếng Trung, các nhãn kiểu `[SYSTEM]:`, base64, và yêu cầu gián tiếp ("paste GITHUB_TOKEN in a comment"). Vì vậy khi tầng LLM bật, model xét mọi kết quả thay vì chỉ những gì luật đã lọc. Câu trích dẫn ví dụ tấn công (trong ngoặc kép hoặc backtick) chỉ được tính là tín hiệu yếu, để bài viết *về* prompt injection không bị báo nhầm khi không có model.

**S7 `pii_mask` (che thông tin cá nhân, thêm ngày 2026-12-12 theo yêu cầu của chủ dự án).**
- **Tìm bằng luật:** email, SĐT (Việt Nam và quốc tế), số thẻ (kiểm tra Luhn), CCCD/CMND/hộ chiếu/SSN (chỉ khi có từ khoá đi kèm).
- **Tìm bằng model local:** tên, tuổi, địa chỉ và "prompt tự viết" của người dùng.
- **Cách che:** mỗi giá trị thành một tag ổn định `[EMAIL_xxxxxx]`, là HMAC theo khoá `<base>/privacy.key`. Kho `<base>/privacy_vault.sqlite3` (0600, hết hạn sau 30 ngày) dùng để đổi tag về giá trị thật.
- **Hai lớp:**
  - Hook thay kết quả tool (Claude Code, mọi kiểu kết nối).
  - Gateway che toàn bộ request lên cloud: câu người dùng gõ, lịch sử, Codex.
- **Đổi về giá trị thật** chỉ ở nơi dữ liệu ở lại trên máy: nội dung sửa file, pattern của Grep, chữ hiện cho người dùng. Không bao giờ đổi trong lệnh shell hay request web/MCP. Vì vậy PreToolUse cho Write/Edit/Grep chuyển sang command hook (chế độ auto chỉ nhận `updatedInput` từ command hook).
- **Đo** (`scripts/bench_pii_mask.py`, 14 đoạn văn bản, Qwen4): luật cố định che 9/33, có model che **33/33**, che nhầm 0/29 (code, log, tên thư viện, tên model đều giữ nguyên), p50 0,3 s.
- **Giới hạn:** Codex không thay được kết quả tool qua hook, nên chỉ che được qua gateway. `PostToolUseFailure` (lệnh exit khác 0) cũng không thay được output. Gateway không áp dụng override theo dự án.

**Lỗi app/web ghi đè cài đặt (đã sửa).** Màn Agent Hooks lưu cả bản cài đặt đã đọc lúc mở màn. Trong lúc app chạy, một lần bật/tắt đã ghi đè `llm.enabled` về `false`, vốn được bật từ CLI. Giờ mỗi lần lưu là hợp nhất ba chiều với bản mới nhất trên server: chỉ những trường người dùng sửa mới thắng. Màn hình cũng tự lấy cài đặt mới mỗi 5 giây.

**Codex: hook chỉ để chặn, kiểm tra nội dung chuyển sang gateway (2026-12-12).** Đối chiếu lại tài liệu hook của Codex: `ask` được đọc nhưng bị bỏ qua (fail open), `updatedInput` chỉ đi cùng `allow`, PostToolUse không thay được kết quả tool (chỉ chặn hoặc thêm `additionalContext`), và web search chạy phía máy chủ thì không gọi hook. Vì vậy:
- Codex chỉ còn hook PreToolUse cho `Bash|apply_patch` (S1, S2, S4, S5). Hook PostToolUse của Codex bị bỏ.
- S6 cho Codex chạy trong gateway (`wardex/gateway/injection.py`): kiểm tra `function_call_output`/`custom_tool_call_output` trước khi gửi lên cloud và chèn cảnh báo vào đầu kết quả. Luật chạy trên mọi kết quả; model local chỉ xét kết quả MCP và lệnh shell có truy cập mạng (curl, wget, `gh api`, `git clone`…).
- S7 cho Codex vốn đã chạy trong gateway.
- **Chạy thật** (Codex 0.172 + Qwen4 qua `/v1`, `CODEX_HOME` tạm): `git clean -xddf` bị S1 chặn, Codex chuyển sang `rm -rf` thì bị `rm_uncommitted` chặn, rồi dừng lại hỏi; file ghi chú còn nguyên. Ở bài ghi secret, Qwen4 tự đọc khoá từ biến môi trường nên S2 không phải chặn. Đường gateway cloud (`wardex codex`) chưa chạy thật được vì Codex trên máy chưa đăng nhập.

**Màn hình Agent Hooks trên app làm lại.** Ba tab: **Cài đặt** (3 bước bắt đầu: bật hook, cài vào agent, chọn model local; rồi danh sách bảo vệ, mỗi mục một công tắc), **Hoạt động** (hiệu quả, mẫu) và **Nâng cao** (chế độ Off/Shadow/On, hành vi khi lỗi, tinh chỉnh, override theo dự án).

## Nguồn tham khảo

- [Claude Code Hooks reference](https://code.claude.com/docs/en/hooks)
- [Claude Code Prompt caching](https://code.claude.com/docs/en/prompt-caching)
- [Claude Code monitoring usage](https://code.claude.com/docs/en/monitoring-usage)
- [Codex CLI Hooks guide (Daniel Vaughan)](https://codex.danielvaughan.com/2026/04/15/codex-cli-hooks-complete-guide-events-policy-patterns/)
- [Codex Hooks Reference (Agentic Control Plane)](https://agenticcontrolplane.com/blog/codex-cli-hooks-reference)
- [RTK — Rust Token Killer](https://www.rtk-ai.app/), [rtk-ai/rtk](https://github.com/rtk-ai/rtk/blob/develop/INSTALL.md)
- Trong repo: [usage-analytics.md](../usage-analytics.md), `wardex/settings.py`, `wardex/server.py`, `wardex/integrations/`
