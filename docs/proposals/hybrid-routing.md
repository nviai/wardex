# Kế hoạch: Hybrid routing (Local / Claude / Auto) + CLI kiểu nouter

Trạng thái: **P1–P4 đã triển khai. P5: spike Codex đã xong, Codex Auto đã triển khai ngày 2026-11-27 nhưng chưa thử với phiên Codex thật. Fallback sang API key (Q4) đã triển khai ngày 2026-11-27.** Hướng dẫn sử dụng: [hybrid-gateway.md](../hybrid-gateway.md).

### Kết quả spike Codex (P5)

- Tài liệu cấu hình chính thức của Codex có: `requires_openai_auth` ("provider dùng xác thực OpenAI"), `chatgpt_base_url` (chỉ dùng cho luồng đăng nhập), `openai_base_url` (ghi đè URL của provider `openai` có sẵn) và các khóa `gateway_oauth.*` dành cho gateway có **đăng nhập riêng**.
- **Không** có chỗ nào nói token đăng nhập ChatGPT được gửi tới `base_url` tùy chỉnh. Claude Code thì khác: docs LLM gateway mô tả rõ cơ chế này.
- Kết luận: Codex Auto **không làm** cho tới khi có tài liệu chính thức, hoặc có một lần thử với Codex thật (cần tài khoản ChatGPT của bạn và sự đồng ý của bạn). Codex hiện có Local (model local) và Codex (đi thẳng), qua lệnh `wardex codex --route local|codex`.
- Nguồn: learn.chatgpt.com/docs/config-file/config-reference (tháng 11/2026).

### Cập nhật P5 (2026-11-27): Codex Auto đã triển khai, chưa thử với Codex thật

- Đọc mã nguồn Codex (openai/codex, `codex-rs`, nhánh main, commit `c587ff1`) thay cho docs. Kết quả:
  - Khi đăng nhập ChatGPT, `base_url` của provider tùy chỉnh được dùng nguyên (`model-provider-info/src/lib.rs`).
  - Có `requires_openai_auth = true` thì Codex gửi chính phiên đăng nhập ChatGPT: `Authorization: Bearer …` và `chatgpt-account-id` (`model-provider/src/auth.rs`, `bearer_auth_provider.rs`).
  - Provider tùy chỉnh chỉ dùng HTTP SSE tới `<base_url>/responses`, không dùng WebSocket.
- Kết luận spike cũ ("không có cơ chế chuyển tiếp") vì thế **không còn đúng**. Codex Auto đã làm theo cùng cách với Claude:
  - `wardex codex --route auto [--local-model …]` thêm provider `wardex_gateway` bằng `-c`, không sửa `~/.codex/config.toml`.
  - Gateway `/gateway/codex/*` chuyển tiếp nguyên header và stream lên `https://chatgpt.com/backend-api/codex`.
  - Đọc quota từ header `x-codex-primary-*`, `x-codex-secondary-*`, `x-codex-credits-*`, hiện trong `wardex status` và `GET /admin/api/gateway`.
  - Khi hết quota (429 `usage_limit_reached`, hoặc vượt ngưỡng chuyển sớm), gửi lại cùng request sang `/v1/responses` local:
    - Bỏ reasoning mã hóa.
    - Đổi tool `custom` (như `apply_patch`) thành function, rồi đổi lời gọi trả về thành `custom_tool_call`, vì Codex chỉ chạy `apply_patch` ở dạng đó.
  - Sau thời điểm reset thì quay lại ChatGPT.
- **Không** có fallback sang API key cho Codex.
- **UI**: đã có trên web dashboard (2026-12-22), **Settings → Integrations**, cho cả Claude Code và Codex.
- **Cần bạn làm**: thử với một phiên Codex thật (cần đăng nhập ChatGPT và sự đồng ý của bạn). Các bước nằm trong [hybrid-gateway.md](../hybrid-gateway.md#verify-with-a-live-session).
Ngày: 2026-11-21

---

## Quyết định đã chốt (2026-11-21)

| # | Quyết định |
|---|---|
| Q1 | **Không** xoay vòng nhiều tài khoản thuê bao. Auto-route = fallback theo model trong cùng tài khoản, rồi sang model local |
| Q2 | ~~**Không** fallback sang API key tính tiền theo token~~ → đổi lại ngày 2026-11-27: **có**, xem Q4 ở mục 9 |
| Q3 | Codex: làm xong Claude (P1–P4) trước, sau đó spike Codex (P5) và báo kết quả trước khi làm tiếp |
| Q4 | Logo: **tạm hoãn**. Bạn sẽ đổi tên app và tạo logo mới sau, nên đợt này không đụng tới logo hay tên app |

Phạm vi đợt này vì thế còn: B, C, E, F (không có API key) và spike D. Không có A.

## 0. Tóm tắt cho người duyệt (bản trước khi chốt)

| Hạng mục | Khối lượng | Hiệu quả | Khuyến nghị |
|---|---|---|---|
| A. Logo mới | Nhỏ | Thấp (thương hiệu) | Làm, nhưng cần bạn chọn hướng thiết kế |
| B. Gateway Claude: Local / Claude / Auto | **Lớn** | **Cao** nếu bạn hay chạm giới hạn 5 giờ hoặc tuần | Làm, đây là phần chính |
| C. Auto-route khi hết quota | Vừa (nằm trong B) | Cao | Làm theo **model** và **sang local**; xem mục 2.3 về xoay vòng nhiều tài khoản |
| D. Codex: Local / Codex / Auto | Lớn, **nhiều rủi ro kỹ thuật** | Trung bình | Làm sau B, cần thử nghiệm trước |
| E. CLI `wardex claude` / `wardex codex` kiểu nouter | Vừa | Cao (dùng hằng ngày) | Làm, mở rộng `wardex launch` sẵn có |
| F. UI trong app | Vừa | Cao | Làm cùng B và E |

Ước lượng tổng: khoảng **3.000–4.500 dòng code mới cộng test**, chia 5 phase (mục 6). Phần lớn công sức nằm ở B (proxy streaming và logic chuyển tuyến) và D (Codex). Nếu chỉ làm A + B + C + E + F, bỏ D, thì còn khoảng 60–65% khối lượng.

---

## 1. Hiện trạng

- Wardex đã có `wardex launch claude` với hai chế độ:
  - **cloud**: Claude Code nói chuyện trực tiếp với Anthropic, Wardex không tham gia.
  - **local**: `ANTHROPIC_BASE_URL` trỏ vào Wardex, mọi request chạy bằng model local.
  - **Chưa có** chế độ lai giữa hai cái.
- Wardex đã phục vụ `/v1/messages` (Anthropic API) và `/v1/responses` (OpenAI) bằng model local.
- `nouter`: gateway Python 3.14 + PostgreSQL, port từ teamclaude (MIT).
  - Gom nhiều tài khoản và xoay vòng theo quota (đọc các header `anthropic-ratelimit-unified-5h/7d-*`).
  - Tính usage theo project.
  - Có CLI `nouter claude` dùng `claude --settings <file>` nên không ghi gì vào cấu hình global.
  - Phần Codex của nouter vẫn ghi "not yet available".

### Ràng buộc kỹ thuật đã kiểm tra trong docs chính thức

1. **Đăng nhập: Wardex không cần lưu token.** Docs Claude Code (LLM gateway) viết: khi chỉ đặt `ANTHROPIC_BASE_URL` mà không có credential của gateway, *phiên đăng nhập claude.ai đã lưu vẫn là credential đang dùng*, và giới hạn usage cùng cách tính tiền của gói vẫn áp dụng. Gateway phải chuyển tiếp nguyên `Authorization` và capability OAuth trong `anthropic-beta`. Như vậy:
   - Người dùng đăng nhập bằng chính Claude Code (`claude /login`).
   - Wardex chỉ chuyển tiếp header, không đọc, lưu hay đổi token.
   - Đây đúng là chế độ `own-login` của nouter, và là cách được Anthropic hỗ trợ chính thức.
2. **Fallback gốc của Claude Code không xử lý chuyện hết quota.** `fallbackModel` / `--fallback-model` chỉ chuyển model khi model bị quá tải hoặc không khả dụng. Lỗi rate-limit và billing *không bao giờ* kích hoạt việc chuyển. Vì vậy auto-route khi hết quota phải do gateway của Wardex tự làm.
3. **Fallback gốc không chuyển sang model có context nhỏ hơn khi đang compaction.** Model local thường có context nhỏ hơn nhiều so với 1M của Claude (xem rủi ro R2).

---

## 2. Thiết kế chính: gateway lai trong Wardex

### 2.1 Ba chế độ cho Claude Code

| Chế độ | Request đi đâu | Ghi chú |
|---|---|---|
| **Local** | Mọi request → model local | Giữ nguyên như hiện tại |
| **Claude** | Mọi request → Anthropic, qua Wardex | Wardex chỉ chuyển tiếp nhưng ghi lại quota và usage. Có thể bật "đi thẳng, không qua Wardex" như chế độ cloud hiện tại |
| **Auto** | Mặc định → Anthropic. Khi hết quota → chuỗi fallback | Có thể chọn thêm "đưa tier Haiku và subagent đơn giản sang local" để tiết kiệm quota |

Gateway là một route mới trong chính server Wardex, không phải service riêng:
- `POST /v1/messages` và `/v1/messages/count_tokens` đi qua bộ định tuyến. Nếu được chọn chạy cloud thì chuyển tiếp lên `api.anthropic.com`, giữ nguyên stream SSE. Nếu chạy local thì gọi vào handler hiện có.
- Request nào đi tuyến nào được quyết định theo: chế độ, tên model trong request, và trạng thái quota hiện tại.

### 2.2 Auto-route khi hết quota

Đọc header quota trên **mỗi** response từ Anthropic (giống nouter): `anthropic-ratelimit-unified-status`, `-5h-utilization`, `-5h-reset`, `-7d-*`, cùng các giới hạn tuần theo model.

Có hai mức xử lý:

1. **Chủ động:** khi mức dùng vượt ngưỡng (mặc định 95%) thì chuyển tuyến *trước* khi bị chặn.
2. **Phản ứng:** khi nhận 429 kèm `unified-status: rejected`, thử lại **cùng request đó** theo chuỗi fallback, và người dùng không thấy lỗi.

Chuỗi fallback do người dùng cấu hình. Ví dụ: `opus → sonnet → local:qwen3.8-27b`.
- **Cloud → cloud** chỉ có tác dụng khi giới hạn là **theo model** (ví dụ hết quota tuần của Opus). Khi giới hạn **chung của tài khoản** (5 giờ hoặc 7 ngày) bị chặn thì mọi model Claude đều bị chặn, nên tuyến cloud tiếp theo vô ích và gateway chuyển thẳng sang local.
- **Cloud → local:** gateway đổi `model` trong request thành model local, bỏ các phần model local không hiểu (thinking block có chữ ký, tham số chỉ dành cho Claude), rồi gọi handler local.
- **Tự quay lại:** sau thời điểm `reset` trong header, request tiếp theo lại đi cloud.
- Mỗi lần chuyển tuyến đều được báo cho người dùng qua `systemMessage` của hook (đã có từ phase trước), và được ghi vào số liệu.

### 2.3 Xoay vòng nhiều tài khoản (tính năng chính của nouter)

nouter "auto route" bằng cách **xoay giữa nhiều tài khoản thuê bao** để vượt giới hạn của từng tài khoản.

**Tôi đề nghị không đưa tính năng này vào Wardex dưới dạng xoay vòng tài khoản thuê bao cá nhân (Claude Pro/Max, ChatGPT Plus/Pro).** Ba lý do:
- Gom nhiều tài khoản thuê bao để vượt giới hạn usage nhiều khả năng vi phạm điều khoản dịch vụ của Anthropic và OpenAI. Chính README của nouter cũng ghi người dùng phải tự chịu trách nhiệm tuân thủ điều khoản. Rủi ro là tài khoản bị khóa.
- Muốn xoay vòng như vậy, Wardex bắt buộc phải lưu token OAuth của nhiều tài khoản. Cách đó ngược với thiết kế ở mục 1.1, nơi Wardex không bao giờ giữ token.
- Phần này chiếm phần lớn độ phức tạp của nouter (`account_manager.py` hơn 3.200 dòng).

**Phương án thay thế, vẫn giữ được "auto route khi hết quota":**
- Fallback theo **model** trong cùng tài khoản (mục 2.2).
- Fallback sang **local**.
- *(Tùy chọn)* Fallback sang **API key** (Anthropic Console, tính tiền theo token). Đây là cách hợp lệ để tiếp tục chạy model cloud khi gói thuê bao đã hết quota. Key được lưu trong Keychain của macOS và có giới hạn chi tiêu do người dùng đặt.

Nếu bạn vẫn muốn xoay vòng nhiều tài khoản thuê bao như nouter, đây là quyết định của bạn, nhưng tôi cần bạn xác nhận rõ (câu hỏi Q1).

### 2.4 Codex: Local / Codex / Auto

- Codex dùng Responses API, gửi tới backend ChatGPT bằng phiên đăng nhập ChatGPT. Cấu hình provider của Codex cho phép đặt `base_url`, nhưng cơ chế **chuyển tiếp nguyên phiên đăng nhập ChatGPT qua một gateway** chưa có tài liệu rõ ràng. Chính nouter cũng chưa làm xong phần này.
- Kế hoạch: **thử nghiệm trước (spike), làm sau.**
  - Chế độ Local cho Codex đã có sẵn (`wardex launch codex`).
  - Chế độ Codex: chạy thẳng lên cloud.
  - Chế độ Auto chỉ làm nếu spike chứng minh được việc chuyển tiếp chạy ổn định. Nếu không, Codex chỉ có Local và Codex, không có Auto.

---

## 3. Đăng nhập tài khoản

- **Không làm màn hình nhập mật khẩu hay OAuth riêng trong Wardex.** Đăng nhập vẫn do chính CLI của từng agent đảm nhận.
- Trong app (màn Integrations): mỗi agent có trạng thái đăng nhập (đã/chưa) và nút **Log in**. Nút này mở Terminal chạy `claude /login` hoặc `codex login`.
- Kiểm tra trạng thái đăng nhập:
  - Claude: dùng `claude auth status` nếu phiên bản có lệnh đó; nếu không thì chỉ kiểm tra file credential có tồn tại.
  - Codex: kiểm tra `~/.codex/auth.json` có tồn tại.
  - Không đọc nội dung token.
- Gói đang dùng (Pro/Max...) và mức quota hiển thị theo header quota mà gateway nhận được ở request gần nhất.

---

## 4. CLI kiểu nouter

Mở rộng `wardex launch` sẵn có, thêm alias ngắn:

| Lệnh | Tác dụng |
|---|---|
| `wardex claude [--route local\|claude\|auto] [--model …] [--fallback a,b,local:x] [-- args]` | Chạy Claude Code qua Wardex. Truyền cấu hình bằng `claude --settings <file tạm>` cộng biến môi trường, nên **không ghi gì vào cấu hình global** (giống `nouter claude`) |
| `wardex codex [--route local\|codex\|auto] [-- args]` | Tương tự cho Codex, dùng override `-c` sẵn có |
| `wardex use gateway\|direct` | Cho lệnh `claude` gõ trơn cũng đi qua Wardex, rồi trả lại **chính xác** như trước. Chỉ đụng tới các key được quản lý; giá trị cũ được lưu trong `~/.wardex/managed.json` (giống `nouter use`) |
| `wardex env [--route …]` | In ra các dòng `export` để dùng với `eval "$(wardex env)"` |
| `wardex status` | Chế độ đang dùng, quota 5h/7d, tuyến đang chạy, trạng thái đăng nhập của từng agent |
| `wardex doctor [--fix]` | Kiểm tra server, đường dẫn CLI, đăng nhập, cấu hình hook, xung đột biến môi trường |

Code chủ yếu viết mới, chỉ tham khảo cách làm của `nouter_cli/claude.py` (MIT, ghi credit trong NOTICE). Không copy được nguyên văn vì nouter dùng Python 3.14, còn Wardex bundle Python 3.11.

---

## 5. Giao diện trong app

- **Integrations → Claude Code:**
  - Chọn chế độ **Local / Claude / Auto**.
  - Sắp xếp chuỗi fallback (danh sách kéo thả, chọn model cloud hoặc model local).
  - Ngưỡng chuyển tuyến chủ động.
  - Tùy chọn "Haiku và subagent chạy local".
  - Trạng thái đăng nhập và nút Log in.
  - Thanh quota 5h/7d.
  - Lệnh `wardex claude` để copy.
- **Integrations → Codex:** như trên, phần Auto ẩn cho tới khi spike thành công.
- **Status / menu bar:** biểu tượng tuyến đang chạy (cloud / local / đã fallback) và thời điểm quota được reset.
- **Agent Hooks → Effect:** thêm các dòng "số lần chuyển tuyến" và "số request đã chạy local thay cho cloud".

---

## 6. Logo

- Logo hiện tại là hình chú chim vẽ nét đen trên nền trắng. Cần thay ở:
  - `AppIcon.icon` (định dạng Icon Composer, có biến thể sáng, tối và tinted).
  - `docs/images/icon-rounded-{light,dark}.svg`.
  - Favicon của web UI.
  - Biểu tượng trên menu bar, nếu dùng chung glyph.
- Cách làm: tôi vẽ **3 phương án SVG** đơn giản, dạng hình học, đọc rõ ở kích thước 16 px trên menu bar. Ví dụ:
  - Chữ "o" lồng tia sáng (chủ đề local inference).
  - Hai luồng hợp lại (chủ đề local + cloud).
  - Chú chim hiện tại được vẽ lại gọn và hình học hơn.
- Tôi render cả 3 phương án ra PNG để bạn chọn, rồi mới thay vào app.
- **Lưu ý:** đây là logo của dự án upstream (jundot/omlx). Nếu bạn định gửi PR lên upstream thì nên tách thay đổi logo ra riêng, hoặc chỉ giữ trong bản fork của bạn.

---

## 7. Lộ trình

| Phase | Nội dung | Kết quả kiểm chứng được |
|---|---|---|
| **P1** | Gateway Claude: chế độ Claude (chuyển tiếp) + Local, đọc quota, test bằng mock upstream | Stream SSE đi qua không đổi byte nào; header `Authorization` và `anthropic-beta` được chuyển nguyên |
| **P2** | Auto: chuỗi fallback, chuyển tuyến chủ động và phản ứng, chuyển đổi request sang local, tự quay lại cloud | Test với 429 giả lập; thử với một phiên Claude Code thật (cần bạn đồng ý dùng tài khoản) |
| **P3** | CLI: `wardex claude`, `wardex use`, `wardex env`, `wardex status`, `wardex doctor` | Test CLI; kiểm tra `use direct` trả lại cấu hình đúng từng byte |
| **P4** | UI trong app + logo | Build app; chụp màn hình (cần quyền Screen Recording) |
| **P5** | Spike Codex, sau đó làm Auto cho Codex nếu spike thành công | Báo cáo kết quả spike trước khi làm tiếp. **Đã làm Auto (2026-11-27), có test với mock upstream; chưa thử với Codex thật** |

---

## 8. Rủi ro

| # | Rủi ro | Cách giảm |
|---|---|---|
| R1 | Chuyển từ Claude sang model local giữa phiên làm **chất lượng giảm rõ**: model local yếu hơn Opus rất nhiều | Thông báo rõ mỗi lần chuyển; cho phép chọn chế độ "chỉ báo, không tự chuyển" |
| R2 | **Context**: hội thoại 200K–1M token không vừa model local (thường 32K–256K) | Gateway kiểm tra kích thước trước khi chuyển. Nếu không vừa thì trả lỗi rõ ràng, gợi ý `/compact`, không cắt bớt âm thầm |
| R3 | Mất prompt cache mỗi lần đổi tuyến | Chỉ quay lại cloud ở đầu một lượt hỏi mới, không chuyển qua lại liên tục |
| R4 | Thinking block có chữ ký của Claude không dùng được ở local, và ngược lại | Gateway bỏ thinking block khi gửi sang local. Khi quay lại Claude, API tự bỏ các block nó không đọc được |
| R5 | Header quota hoặc API của Anthropic thay đổi | Tách phần đọc header ra một module riêng có test; nếu đọc không được thì coi như "không biết quota" và chỉ dựa vào lỗi 429 |
| R6 | Codex chuyển tiếp không ổn định hoặc không được hỗ trợ | Spike trước (P5); Codex Auto là tùy chọn. Mã nguồn Codex xác nhận cơ chế chuyển tiếp; backend ChatGPT có chấp nhận provider không mang tên "OpenAI" hay không thì còn phải thử với phiên thật |
| R7 | Điều khoản dịch vụ | Không lưu token; không xoay vòng nhiều tài khoản thuê bao (trừ khi bạn quyết định khác ở Q1) |

---

## 9. Câu hỏi cần bạn quyết định

- **Q1.** Xoay vòng nhiều tài khoản thuê bao như nouter: (a) không làm, chỉ fallback theo model + local + API key (khuyến nghị), hay (b) vẫn làm?
  - **Đã chốt (2026-11-27): (a) không làm.** Chỉ dùng một tài khoản thuê bao (phiên đăng nhập của chính Claude Code).
- **Q2.** Codex: làm trong đợt này (P5), hay để sau khi Claude ổn định?
- **Q3.** Logo: bạn có hướng thiết kế hay màu chủ đạo mong muốn không, hay để tôi đề xuất 3 phương án?
- **Q4.** Fallback sang API key (tính tiền theo token): có cần không?
  - **Đã chốt (2026-11-27): có, và đã triển khai.** Tùy chọn, mặc định tắt. Thứ tự trong Auto: model được yêu cầu → chuỗi fallback (cùng gói thuê bao) → model được yêu cầu trên API key → model local.
  - Gateway bỏ header `Authorization` (phiên đăng nhập), gửi `x-api-key`, và bỏ các cờ `oauth-*` trong `anthropic-beta`.
  - Key lưu trong `settings.json` của Wardex (quyền 0600, giống `auth.api_key`), hoặc biến môi trường `WARDEX_ANTHROPIC_API_KEY`. Không ghi log, không trả về qua API; chỉ hiện "đã có key" và 4 ký tự cuối.
  - Mỗi lần chuyển sang API key được ghi thành sự kiện định tuyến; số request và token tính tiền trên key được đếm riêng (`wardex status`, `GET /admin/api/gateway`, app).
  - Có giới hạn token theo ngày (tùy chọn); vượt giới hạn thì chuyển sang local.
  - Chưa làm: giới hạn theo USD, lưu key trong Keychain của macOS (mục 2.3 ban đầu đề xuất Keychain).
