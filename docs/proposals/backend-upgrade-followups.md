# Việc còn lại sau lần nâng cấp backend 2026-12-08

Trạng thái: **Ghi chú cho các task sau.** Lần nâng cấp này (nhánh `chore/upgrade-mlx-backends`) đã đưa mlx-vlm lên 0.8.4, mlx-audio lên 0.6.10, mlx-embeddings lên 9b28270, mlx-lm lên c4c9c76, transformers lên 5.27 và huggingface-hub lên 2.6. Hai thứ dưới đây được cố ý giữ lại.
Ngày: 2026-12-08

---

## 1. MLX 0.32.5 (vẫn giữ 0.32.4)

**Vì sao chưa lên:** với 0.32.5, 42 test khớp tuyệt đối (bitwise) bị lệch:
- `test_mlx_vlm_glm5_next_compat.py` (24) và `test_glm5_next_mtp.py` (8)
- `test_deepseek_v4_dspark.py` (5)
- `test_mimo_v2_patch.py` (4)
- `test_deepseek_v41.py::test_prefill_engram_dedupe_matches_undeduped`

Khi giữ 0.32.4 và nâng các gói khác thì cả 711 test của các file này đều qua.

**Nguyên nhân:** MLX 0.32.5 đổi các phép có sẵn mà các kernel gộp của Wardex vốn khớp tuyệt đối với chúng:
- `quantized_matmul` cho 3–16 dòng giờ chạy `qmv_mma` / `qmv_nax` (#4712, #4787, #4860, #4827, #4890).
- Tile `qmv_wide` tăng từ 5 lên 8 dòng (#4728).
- NAX tách K ở số dòng trung bình (#4682, #4781).
- Có đường `sdpa_split` mới cho truy vấn ≤8 token với 33–128 dòng xếp chồng (#4723).

Đường 1 dòng (`qmv`, `qmv_fast`) không đổi.

**Cần làm khi lên 0.32.5:**
1. Áp `patches/mlx-0.32.5-custom-kernels.patch`:
   - `affine_qmm_nax.metal`: thêm tham số template `U = T` và `k_end = K` cho `qmm_t_nax_tgp_impl`.
   - `command_buffer_caps.cpp`: dùng `config::update` cho `MLX_MAX_OPS/MB_PER_BUFFER`. Từ 0.32.5, `needs_commit()` đọc giá trị qua `config::get`, và hàm này lưu đệm ngay lần đầu, nên ghi vào trường riêng của `Device` không còn tác dụng. Đã kiểm tra: đặt 200/512 thì đọc ra đúng 200/512.
2. Chọn một trong hai hướng cho các kernel gộp của GLM-5-Next, DeepSeek-V4 dspark, MiMo-V2 và DeepSeek-V4.1 engram:
   - viết lại theo kernel nhiều dòng mới để khớp tuyệt đối trở lại; hoặc
   - đổi kết quả tham chiếu sang tính từng dòng.

   Sau đó chạy lại các test kiểm tra MTP verify cho cùng kết quả với decode thường.
3. Đo lại các ngưỡng tốc độ trong `row_exact_qmv.py`, `qwen35_verify_qmm.py`, `batched_decode_qmm.py`, và tile 5 dòng trong `lowbit_qmv.cpp`.
4. `sdpa256_attention.py`: `_over_vector_thread_limit` và `_split_query_rows` thành thừa, vì upstream đã sửa lỗi giới hạn thread ở fp16 head-dim 256 trên M1/M2 (#4719, #4708).
5. Giữ cách chuyển hướng `gather_qmm` riêng cho M5 (issue #2267). Kernel của 0.32.5 vẫn giống hệt 0.32.4.
6. Đổi tên `tests/test_mlx0324_compat.py` cho khớp phiên bản mới, và sửa các ghi chú "0.32.4" trong `pyproject.toml` và `.github/workflows/build-wheels.yml`.

**0.32.5 còn sửa thêm:**
- reshape sau transpose trả sai thứ tự phần tử (#4915);
- command queue không được giữ lại khi một worker thread khởi tạo MLX đầu tiên (#4936).

---

## 2. mlx-lm sau "New models layout" (#2082, 2d4df8d)

**Vì sao chưa lên:** từ 2d4df8d, mlx-lm chuyển phần dùng chung sang `mlx_lm.layers` và đổi mỗi model thành một package. Lên main (3c5fda5) thì khoảng 190 file test không nạp được.

**Các module chuyển đi:**

| Cũ | Mới |
|---|---|
| `rope_utils` | `layers.rope` |
| `switch_layers` | `layers.moe` |
| `pipeline` | `layers.distributed` |
| `ssm` | `layers.recurrent` |
| `gated_delta` | `kernels.gated_delta` |
| `bitlinear_layers` | `layers.common` |
| `base.create_attention_mask`, `create_causal_mask`, … | `layers.attention` |

`activations` và `mla` bị xoá.

**Cần làm khi lên:**
- Sửa khoảng 100 chỗ import trong `wardex/`. Nhiều nhất là ở `patches/{qwen35_*, laguna, k2_horizon, raon1_mini, glm_moe_dsa, mlx_lm_mtp/*, deepseek_v4}`.
- Đổi các khoá `mlx_lm.models.*` trong `_NUMERICS_REVISIONS` và `_QWEN35_LM_MODULES`, vì class giờ nằm ở `mlx_lm.models.<x>.layers` / `.model`.
- Kiểm tra các type bị đổi thành remap (`qwen3_5_moe`, `qwen3_vl_moe`, `solar_open`, `pixtral`) và các class bị đổi tên.
- Đường module của model đa phương thức đổi từ `model.language_model.*` thành `model.model.language_model.*`.
- mlx-embeddings 9b28270 (`openai_privacy_filter`, `gemma3_text`, `lfm2`, `qwen3_vl`) cũng import theo cấu trúc cũ.

---

## 3. Việc nhỏ khác

- `wardex/patches/index_cache.py` thay `DeepseekV32Attention.__call__` bằng bản dense cũ. Khi bật `index_cache_freq`, nó bỏ qua sparse prefill mới của mlx-lm. Kết quả vẫn đúng nhưng chậm hơn ở ngữ cảnh dài.
- Model `qwen4_moe_text` và Qwen4 dense (`qwen4`, `qwen4_text`) chưa chạy được bằng bản `qwen4_exp` của Wardex: bản vendor cố định khối MoE và thiếu `mlp_class` / `decoder_layer_class`.
- Video của Qwen4 cần native-video gate (oMLX PR 5957).
- `oq.py`, `oqh`, phần gợi ý model và benchmark trong admin vẫn chỉ nhận `qwen4_exp`, chưa nhận `qwen4_moe`.
- Có thể bỏ `_patch_prompt_utils` (Qwen4) và hook YaRN trong `qwen35_yarn.py`, vì upstream đã tự xử lý.
