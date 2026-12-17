# 现场真实业务测试脚本（小样本）

> 目标：在不放大风险的前提下，确认 `local-ai + gpt-5.2` 与 Tag Cleanup 真实链路可用。> 原则：先小样本、先 dry_run、后 write。

## 0) 准备
- [ ] 打开 `bot_settings`，确认：
  - [ ] provider_key = `local-ai`
  - [ ] base_url = `https://llm.example.com`（不要手动加 `/v1`）
  - [ ] model = `gpt-5.2`
  - [ ] api_key 显示为 `*****`
  - [ ] use_responses_mode = `auto`
  - [ ] enabled = `true`

## 1) 连通性烟测（3~5 标签）
- [ ] 进入 `/tag_cleanup`
- [ ] 输入 3~5 个标签（建议含同义/废弃）
- [ ] 点击 `Generate Suggestions`
- [ ] 记录耗时与结果截图

通过标准：
- [ ] 可返回建议（非空）
- [ ] 无明显 provider/model 调用错误

## 2) 人工审核链路
- [ ] 选中部分建议执行 `Accept Selected`
- [ ] 选中部分建议执行 `Reject Selected`
- [ ] 至少一次 `Edit Selected`（改 final target）
- [ ] 使用筛选器测试：action / decision / confidence

通过标准：
- [ ] 决策状态变化正确
- [ ] edit_accept 后 final target 正确

## 3) 导出 + Dry Run
- [ ] 点击 `Export JSON`，保存文件
- [ ] 点击 `Dry Run Apply`
- [ ] 记录摘要（accepted/rejected/rename/merge/deprecate）

通过标准：
- [ ] 导出字段完整：source_tag/final_action/final_target_tag/final_category
- [ ] dry run 摘要与页面决策一致

## 4) 小样本真实写入（低风险）
- [ ] 点击 `Apply (Write)`
- [ ] 输入确认词 `APPLY`
- [ ] 写入后执行 `Load Session` 复核

通过标准：
- [ ] write 成功
- [ ] rejected 项未被应用
- [ ] edited 项按 final 值生效

## 5) 指标复核
- [ ] 检查 `/api/ai/health`
- [ ] 检查 `/api/ai/metrics-summary?window=1h`

通过标准：
- [ ] provider/model request_count 有增长
- [ ] success_rate 正常，无异常失败尖峰

## 6) 结论
- [ ] 本轮结果：通过 / 不通过
- [ ] 阻断问题列表：
  - [ ] 问题1：
  - [ ] 问题2：
- [ ] 是否进入下一批（10~20 标签）：是 / 否
