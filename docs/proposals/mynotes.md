 1. Chạy app để debug

  cd ~/Workspaces/wardex
  scripts/dev-app.sh            # bản Debug (mặc định)
  scripts/dev-app.sh stage      # bản đầy đủ từ `make app`, giống bản phát hành
  scripts/dev-app.sh --fresh    # xóa dữ liệu dev rồi chạy lại từ đầu

  Script sẽ:
  - Tắt app Wardex đang chạy, nếu có.
  - Tạo thư mục dữ liệu riêng ~/.wardex-dev có sẵn settings.json (cổng 8766, API key wardex-dev-key), nên app bỏ qua Welcome wizard. ~/.wardex thật của bạn không bị đụng tới.
  - Build bản Debug (chỉ phần Swift, build lại theo kiểu incremental) rồi mở app.
  - In ra đường dẫn log, lệnh CLI và lệnh gọi admin API.

  2. Vòng lặp sửa code

  ┌─────────────────────────────────────────┬────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┐
  │                 Bạn sửa                 │                                                                       Cách thấy thay đổi                                                                       │
  ├─────────────────────────────────────────┼────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Python (wardex/…)                         │ Bấm Restart Server trong app (menu bar), hoặc chạy lại script. Không cần build lại: bản Debug chạy server bằng .venv/bin/python qua biến WARDEX_PYTHON_OVERRIDE. │
  ├─────────────────────────────────────────┼────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Swift (apps/wardex-mac/…)                 │ Chạy lại scripts/dev-app.sh; script tự build incremental.                                                                                                      │
  ├─────────────────────────────────────────┼────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┤
  │ Muốn kiểm tra bản cuối giống người dùng │ make app rồi scripts/dev-app.sh stage.                                                                                                                         │
  └─────────────────────────────────────────┴────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┘

  Lệnh make app cần chạy với Python trong .venv:
  PYTHON_BIN=$PWD/.venv/bin/python PATH=$PWD/.venv/bin:$PATH make app

  3. Debug bằng Xcode (đặt breakpoint trong Swift)

  1. Mở apps/wardex-mac/Wardex.xcodeproj, chọn scheme Wardex.
  2. Vào Product → Scheme → Edit Scheme… → Run → Arguments → Environment Variables, thêm:
     - WARDEX_BASE_PATH = /Users/crystal/.wardex-dev
     - WARDEX_PYTHON_OVERRIDE = /Users/crystal/Workspaces/wardex/.venv/bin/python
  3. Bấm ⌘R. Breakpoint trong Swift hoạt động bình thường; log của server Python nằm ở file log (xem mục 4).

  4. Xem log và trạng thái

  tail -f ~/.wardex-dev/logs/server.log                   # log server
  tail -f ~/Library/Application\ Support/Wardex/logs/*.log # log của app và menu bar
  WARDEX_BASE_PATH=~/.wardex-dev .venv/bin/wardex status
  WARDEX_BASE_PATH=~/.wardex-dev .venv/bin/wardex doctor
  curl -H "Authorization: Bearer wardex-dev-key" http://127.0.0.1:8766/admin/api/gateway
  curl -H "Authorization: Bearer wardex-dev-key" http://127.0.0.1:8766/admin/api/agent-hooks

  5. Chạy test

  .venv/bin/python -m pytest -q tests/test_gateway.py tests/test_gateway_cli.py tests/test_agent_hooks.py
  .venv/bin/python -m pytest -q -n 8      # toàn bộ suite, khoảng 3–4 phút

  Đừng chạy test song song với make app: bước build ghi đè file kernel đúng lúc test đang dùng, gây ra hàng trăm test fail giả.

  6. Tắt

  pkill -f Wardex.app/Contents/MacOS/Wardex

  Lưu ý

  - Lần đầu trên máy mới cần chuẩn bị một lần (tôi đã làm trên máy này): xcodebuild -runFirstLaunch, xcodebuild -downloadComponent MetalToolchain, tạo .venv bằng uv, và cài nanobind cùng cmake vào .venv (cần cho custom kernels).
  - Bản dev và bản cài thật dùng chung bundle id app.wardex, nên chỉ chạy được một bản tại một thời điểm. Script tự tắt bản đang chạy trước khi mở.
  - Script mới, chưa commit, nằm trên branch feat/hybrid-gateway cùng các thay đổi khác.
