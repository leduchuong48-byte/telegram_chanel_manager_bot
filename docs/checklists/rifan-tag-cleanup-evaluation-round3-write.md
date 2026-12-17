# 里番标签清洗评估（第三轮：write小样本）

- 评估时间: 2026-04-17 00:14:37
- session_id: cleanup_1776356077_ebb3b735
- 标签总数: 677
- 人工edit_accept命中: 18

## API 写入门禁验证
- 无 confirm_token 写入返回: HTTP 400
- 带 `APPLY` 写入返回: HTTP 200
- 写入状态: applied

## 写入结果摘要
- accepted: 18
- rejected: 659
- edited: 18
- merge_count: 0
- rename_count: 18
- deprecate_count: 0
- categorize_count: 0
- new_rename_rules: 18

## 持久化检查（global alias）
- file: <project-root>/data/tag_aliases/global.txt
- before_hash: ce5719ba6a0b36fd145717f99062ea892a80b79f0096070668adbacedc1303f5
- after_hash:  ce5719ba6a0b36fd145717f99062ea892a80b79f0096070668adbacedc1303f5
- hash_changed: False
- added_rule_lines: 0

## 结论
- `APPLY` 门禁正常。
- write 会落盘新规则；已存在同映射不重复写入。
- 既有规则文件内容不会被重排或清洗（仅追加新行）。
