# Đề xuất: Chọn một backend khi khởi động, tách MLX khỏi server, và app đa nền tảng

Trạng thái: **Phase A, B, C là kế hoạch, chưa triển khai.** Phase D đã đổi hướng và bắt đầu làm ngày 2026-12-20 (xem mục 6). Mỗi phase còn lại sẽ được giao thành một task riêng.
Ngày: 2026-12-07, sửa mục 1 và mục 6 ngày 2026-12-20
Phạm vi: server Wardex (`wardex/`), CLI, app desktop (`apps/wardex-desktop`), web dashboard (`apps/wardex-web`), đóng gói (`packaging/`)

---

## 1. Những gì đã chốt

- **Server vẫn viết bằng Python.** Không viết lại server.
- **Trước mắt giữ cả 3 backend AI hiện có:** MLX (chạy ngay trong tiến trình server), Splash và ANEMLL Forge (hai chương trình chạy riêng).
- **Một bộ giao diện duy nhất: web dashboard (`apps/wardex-web`).** App desktop là một vỏ Rust viết bằng Tauri (`apps/wardex-desktop`): nó chạy và giám sát server, đặt biểu tượng ở khay hệ thống, và hiển thị web dashboard trong một cửa sổ. Quyết định ngày 2026-12-20, thay cho hướng cũ "app Rust native, không dùng web" (ngày 2026-12-07).
- **Thứ tự:** vỏ Tauri chạy ổn định trên macOS trước, thay cho app Swift (`apps/wardex-mac`). Windows và Linux tính sau.
- **Mục tiêu lâu dài:** chạy được trên Windows và Linux. Server hỗ trợ thêm các backend llama.cpp, vLLM, Ollama.

---

## 2. Hiện trạng (đo ngày 2026-12-07)

**Cách server chọn backend**
- Backend được chọn **theo từng model**, trong `EnginePool.external_engine_id` (`wardex/engine_pool.py`):
  - Model dạng Forge (`.aimodel`) thì chạy bằng ANEMLL Forge.
  - Model có đặt `external_engine` trong cài đặt riêng, hoặc file GGUF, thì chạy bằng Splash.
  - Còn lại chạy bằng MLX.
- Nếu nạp nhiều model thì cả ba backend có thể chạy cùng lúc.
- Splash và Forge chỉ được bật khi nạp tới model cần chúng. Forge chặn việc biên dịch trong lúc nạp sẵn model lúc khởi động (`STARTUP_PRELOAD`).
- Splash và Forge dùng chung khung `wardex/engine/external_process.py`: chạy chương trình trên một cổng local, chuyển request qua API kiểu OpenAI, giám sát tiến trình bằng process group và một shell canh chừng. Phần giám sát này chỉ chạy được trên macOS và Linux (POSIX).

**Mức độ phụ thuộc vào MLX**
- 282 trên 643 file trong `wardex/` nạp `mlx` ngay ở đầu file.
- `wardex/server.py` nạp các engine MLX ngay ở đầu file (dòng 221–227). Vì vậy server không khởi động được khi không có MLX.
- `import wardex.server` tốn khoảng **446 MB RAM và 2 giây**, nạp 446 module MLX và cả torch. Riêng `mlx.core` chỉ khoảng 12 MB.
- `pyproject.toml` chỉ khai báo hệ điều hành MacOS.

**Hai bộ giao diện song song**
- `apps/wardex-web`: khoảng 42.6 nghìn dòng (HTML, JS, Python). Gồm dashboard (trạng thái, model, cài đặt, benchmark, cluster, log, lượng dùng, hook, gợi ý), trang chat, trang đăng nhập, bản dịch hơn 10 ngôn ngữ.
- `apps/wardex-mac`: 162 file Swift, khoảng 61 nghìn dòng. App native gọi `/admin/api/*`. Cấu trúc dữ liệu được chép tay vào `Sources/Net/DTO/`. **Đã gỡ khỏi repo ngày 2026-12-20**, thay bằng `apps/wardex-desktop` (xem mục 6).

**Dung lượng app** (`build/Stage/Wardex.app`)
- Tổng 1.6 GB, trong đó Python 1.5 GB. File chạy Swift 44 MB, là bản universal (x86_64 + arm64) và chưa strip. Với vỏ Tauri (đo ngày 2026-12-20): bundle 1.3 GB, file chạy của vỏ 12 MB, chỉ arm64, đã strip.
- Các gói lớn nhất: `mlx` 234 MB, `llvmlite` + `numba` 156 MB, `transformers` 119 MB, `scipy` 99 MB, `onnxruntime` 84 MB, `cv2` 65 MB, `modelscope` 63 MB, `sklearn` 48 MB. Nhóm chuyển văn bản thành giọng nói (`spacy`, `misaki`, `espeakng`, `babel`, `pycountry`…) khoảng 150 MB.

---

## 3. Phase A: chọn một backend khi khởi động (task tiếp theo)

**Mục tiêu:** mỗi lần khởi động server chỉ dùng một trong ba backend. Khi không dùng MLX thì không nạp MLX.

- Thêm cài đặt chung `engine.backend`, nhận một trong các giá trị `mlx` (mặc định), `splash`, `anemll_forge`.
  - Chọn được trong app, trong màn hình cài đặt ban đầu, và qua CLI `wardex start --backend <id>`.
- Server chỉ dùng backend đã chọn.
  - Model nào backend đó không chạy được thì vẫn hiện trong danh sách, nhưng bị đánh dấu không dùng được, kèm lý do.
  - **Không tự chuyển sang backend khác**, giống cách `_selected_splash_target` đang làm.
- Đổi backend thì **khởi động lại server**. Không đổi nóng khi đang chạy.
- Chỉ nạp engine MLX khi cần, không nạp sẵn lúc khởi động. Khi backend khác `mlx` thì không được `import mlx*` lúc khởi động.
- Gateway cho Claude và Codex trên cloud không bị ảnh hưởng.

**Cần chốt trước khi làm**
1. Embedding, reranker, chuyển giọng nói thành chữ và ngược lại, model đọc ảnh hiện chỉ chạy được bằng MLX. Khi chọn Splash hoặc Forge thì:
   - (a) tắt các tính năng này; hoặc
   - (b) vẫn cho MLX chạy riêng các model phụ trợ, chỉ nạp MLX khi dùng tới. **Đề xuất: (b).**
2. Model mặc định không chạy được trên backend mới chọn thì:
   - tự chọn model đầu tiên chạy được; hoặc
   - để trống và báo cho người dùng. **Đề xuất: tự chọn.**

**Tiêu chí hoàn thành**
- Với backend `splash` hoặc `anemll_forge`, trong `sys.modules` không có module `mlx*` cho tới khi có request cần MLX. RAM lúc server rảnh thấp hơn rõ so với khoảng 475 MB hiện tại.
- Có test cho phần định tuyến model theo backend, cho model bị đánh dấu không dùng được, và cho việc đổi backend.

---

## 4. Phase B: tách MLX khỏi lõi server

**Mục tiêu:** phần lõi (API, gateway, admin, hook, định tuyến, backend chạy ngoài) chạy được trên Linux và Windows mà không cần MLX.

- Biến các engine MLX thành phần bổ sung, chỉ nạp trên Mac chip Apple. Phase A đã làm một phần việc này.
- Cân nhắc chạy MLX thành tiến trình riêng. Nếu làm vậy, giao tiếp giữa lõi và MLX phải phong phú hơn API kiểu OpenAI: thống kê cache, tiến độ prefill, bộ nhớ, nạp và gỡ model, cluster.
- **Cách kiểm tra:** chạy server trong Docker Linux không cài MLX.
- **Việc riêng cho Windows:**
  - `external_process.py` dùng process group và `killpg`, phải viết lại.
  - Các đường dẫn `~/Library/...`.
  - Các script shell trong `~/.wardex/bin`.
  - Đường dẫn và shell cho hook của Claude Code và Codex.
- **Đóng gói Python cho từng hệ điều hành** bằng venvstacks: Linux CPU, Linux CUDA, Windows.

---

## 5. Phase C: thêm backend

Thêm các engine mới theo khung `external_process.py`, mỗi engine khoảng 1–2 nghìn dòng (ước lượng theo kích thước Splash và Forge).

1. **llama.cpp** (`llama-server`): làm đầu tiên, vì chạy được trên Windows, Linux và Mac với CUDA, Vulkan, Metal hoặc CPU. Repo đã nhận diện được file GGUF.
2. **vLLM**: cho Linux có GPU NVIDIA.
3. **Ollama**.

---

## 6. Phase D: vỏ desktop bằng Tauri (đang làm, macOS trước)

```
Vỏ Rust / Tauri (khay hệ thống, một cửa sổ, giám sát server)
      │  cửa sổ mở http://127.0.0.1:<cổng>/admin  (web dashboard)
Lõi Python (gateway, API, admin, hook, định tuyến, web dashboard)
      ├── backend MLX        (Mac chip Apple)
      ├── Splash, ANEMLL Forge (Mac)
      ├── llama.cpp          (mọi nền tảng)
      ├── vLLM / Ollama
      └── Claude / Codex cloud
```

**Vì sao đổi hướng (2026-12-20):** hướng cũ là viết lại toàn bộ giao diện bằng Rust native (iced hoặc egui). Làm vậy thì có ba bộ giao diện phải giữ cho khớp nhau trong lúc chuyển (Swift, web, Rust), và mỗi màn hình phải viết lại. Web dashboard đã có đủ chức năng và đã chạy trên mọi hệ điều hành. Dùng Tauri thì vỏ desktop chỉ còn vài nghìn dòng Rust, không có màn hình nào phải viết hai lần.

**Vỏ làm gì (`apps/wardex-desktop`):**
- Chạy server Python, kiểm tra `/health`, tự khởi động lại khi server chết (5, 10, 20 giây, tối đa 3 lần), dừng server khi app thoát.
- Biểu tượng khay hệ thống với menu: trạng thái, Start / Stop / Force Restart, mở dashboard, Chat, tạm dừng Agent Hooks, Settings, mở log, Quit.
- Một cửa sổ: trang cài đặt lần đầu và trang trạng thái server là trang riêng của vỏ (`ui/`); khi server chạy thì cửa sổ hiển thị web dashboard và tự đăng nhập.
- Socket điều khiển cho lệnh `wardex start | stop | restart | status`, và cài lệnh `wardex` vào `~/.wardex/bin`.
- Web dashboard là trang từ xa đối với vỏ: nó không gọi được lệnh nào của vỏ (`capabilities/default.json` chỉ cho trang riêng của vỏ).

**App Swift (`apps/wardex-mac`) đã được gỡ khỏi repo ngày 2026-12-20.** Phần đã commit vẫn lấy lại được từ git.

**Không có trong vỏ, so với app Swift:** Ask AI (bảng hỏi nhanh bằng phím tắt và giọng nói), các số liệu trên thanh menu, menu con Models, tự cập nhật. Những màn hình chỉ app Swift có (định tuyến Claude / Codex đầy đủ, tìm kiếm trong cài đặt) phải được làm trên web dashboard.

**Đóng gói macOS:** `make app` gọi `apps/wardex-desktop/scripts/build.sh`. Script build bằng `cargo`, tự dựng `Wardex.app` (không cần Tauri CLI hay Node), chép các lớp Python của venvstacks vào, rồi ký ad-hoc.

**Việc còn lại:**
1. Tìm kiếm trong cài đặt trên web. Các màn hình khác chỉ app Swift có đã chuyển sang web: cài đặt server (2026-12-21), định tuyến Claude / Codex (2026-12-22, **Settings → Integrations**).
2. Windows và Linux: phần dừng tiến trình trong `src/server.rs` đang dùng tín hiệu POSIX; socket điều khiển là Unix socket; cần đóng gói Python cho từng hệ điều hành (Phase B).
3. Ký và notarize bản macOS, rồi mới bật tự cập nhật.

**Câu hỏi mở:** có hỗ trợ máy chủ Linux không có màn hình không? Web dashboard và lệnh `wardex` vẫn dùng được trong trường hợp đó mà không cần vỏ.

---

## 7. Việc nhỏ, làm lúc nào cũng được

- Tách bộ Python thành bản cơ bản và các phần thêm tải khi cần (âm thanh, ảnh, chuyển văn bản thành giọng nói). Ước lượng giảm khoảng 500–700 MB, chưa kiểm tra cây phụ thuộc.
- Repo chưa có git remote (`nviai/wardex`).
