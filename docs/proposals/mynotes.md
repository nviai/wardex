 1. Chạy app để debug

  cd ~/Workspaces/nviai/wardex
  scripts/dev-app.sh            # bản Debug (mặc định)
  scripts/dev-app.sh stage      # bản đầy đủ từ `make app`, giống bản phát hành
  scripts/dev-app.sh --fresh    # xóa dữ liệu dev rồi chạy lại từ đầu

  Script sẽ:
  - Tắt app Wardex đang chạy, nếu có.
  - Tạo thư mục dữ liệu riêng ~/.wardex-dev có sẵn settings.json (cổng 8766, API key wardex-dev-key), nên app bỏ qua trang cài đặt lần đầu. ~/.wardex thật của bạn không bị đụng tới.
  - Build bản Debug của vỏ Rust bằng cargo (build lại theo kiểu incremental) rồi chạy nó. Bản Debug là một chương trình trần, không phải app bundle: không có biểu tượng Dock riêng. Mở cửa sổ bằng biểu tượng Wardex trên menu bar → Open Wardex.
  - In ra đường dẫn log, lệnh CLI và lệnh gọi admin API.

  2. Vòng lặp sửa code

  ┌─────────────────────────────────────────┬───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┐
  │                 Bạn sửa                 │                                                                       Cách thấy thay đổi                                                                      │
  ├─────────────────────────────────────────┼───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Python (wardex/…)                       │ Bấm Force Restart trong menu của app, hoặc chạy lại script. Không cần build lại: bản Debug chạy server bằng .venv/bin/python qua biến WARDEX_PYTHON_OVERRIDE. │
  ├─────────────────────────────────────────┼───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Rust (apps/wardex-desktop/src/…)        │ Chạy lại scripts/dev-app.sh; cargo tự build incremental.                                                                                                      │
  ├─────────────────────────────────────────┼───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Trang của vỏ (apps/wardex-desktop/ui/…) │ Chạy lại scripts/dev-app.sh: các trang này được nhúng vào file chạy lúc build.                                                                                │
  ├─────────────────────────────────────────┼───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Web (apps/wardex-web/…)                 │ Tải lại trang trong cửa sổ (menu View → Reload); sau khi sửa CSS hoặc bản dịch thì chạy make web trước.                                                       │
  ├─────────────────────────────────────────┼───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Muốn kiểm tra bản cuối giống người dùng │ make app rồi scripts/dev-app.sh stage.                                                                                                                        │
  └─────────────────────────────────────────┴───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┘

  Lệnh make app cần chạy với Python trong .venv:
  PYTHON_BIN=$PWD/.venv/bin/python PATH=$PWD/.venv/bin:$PATH make app

  3. Debug vỏ Rust

  cd apps/wardex-desktop
  cargo test                                   # test của vỏ, không cần server thật
  WARDEX_BASE_PATH=~/.wardex-dev WARDEX_PYTHON_OVERRIDE=$PWD/../../.venv/bin/python cargo run

  Vỏ ghi việc nó làm vào ~/Library/Application Support/Wardex/logs/desktop.log (khởi động server, trang nào được mở, lỗi).
  Để lái cửa sổ thật bằng script, xem mục "Desktop app tests" trong docs/TESTING.md.

  4. Xem log và trạng thái

  tail -f ~/Library/Application\ Support/Wardex/logs/server.log    # log server
  tail -f ~/Library/Application\ Support/Wardex/logs/desktop.log   # log của vỏ
  WARDEX_BASE_PATH=~/.wardex-dev .venv/bin/wardex status
  WARDEX_BASE_PATH=~/.wardex-dev .venv/bin/wardex doctor
  curl -H "Authorization: Bearer wardex-dev-key" http://127.0.0.1:8766/admin/api/gateway
  curl -H "Authorization: Bearer wardex-dev-key" http://127.0.0.1:8766/admin/api/agent-hooks

  5. Chạy test

  .venv/bin/python -m pytest -q tests/test_gateway.py tests/test_gateway_cli.py tests/test_agent_hooks.py
  .venv/bin/python -m pytest -q -n 8      # toàn bộ suite, khoảng 3–4 phút

  Đừng chạy test song song với make app: bước build ghi đè file kernel đúng lúc test đang dùng, gây ra hàng trăm test fail giả.

  6. Tắt

  Biểu tượng Wardex trên menu bar → Quit Wardex (server dừng theo).

  Lưu ý

  - Lần đầu trên máy mới cần chuẩn bị một lần (tôi đã làm trên máy này): xcodebuild -runFirstLaunch, xcodebuild -downloadComponent MetalToolchain, tạo .venv bằng uv, và cài nanobind cùng cmake vào .venv (cần cho custom kernels).
  - Bản dev và bản cài thật dùng chung bundle id app.wardex, nên chỉ chạy được một bản tại một thời điểm. Script tự tắt bản đang chạy trước khi mở.
