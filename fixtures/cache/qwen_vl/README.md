# 千问 VL 元素提案样例

本目录存放 `app/tools/qwen_vl.py` 的录制结果：`<图片 sha256>.json`，`index.json` 是索引。

- 默认 `ELEMENT_VLM_CACHE_ONLY=true` 只回放这里的样例，不联网、不耗 token；
- 录制会真实调用 DashScope（需要 `DASHSCOPE_API_KEY`，按 token 计费）：

  ```bash
  python scripts/record_qwen_vl_sample.py <图片> --live
  ```

- 未录制的图片在 `ELEMENT_VLM_MODE=supplement` 下自动降级为启发式拆分。
