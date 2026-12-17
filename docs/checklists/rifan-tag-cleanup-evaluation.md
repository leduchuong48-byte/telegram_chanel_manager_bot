# 里番标签清洗评估（Dry Run）

- 评估时间: 2026-04-16 23:49:26
- 数据源: `data/tag_groups/-1003918648695.txt`
- 原始标签行数(含重复): 677
- 归一化后标签数: 677
- 高置信建议数: 1

## 策略
- 本次仅执行 `dry_run`，不落库写入规则。
- 自动审核规则：`rename/merge/deprecate` 且置信度 >= 0.85 则接受，其余拒绝。

## 建议分布
- keep: 676
- rename: 1

## 规则来源分布
- ai_suggested: 676
- existing_rule: 1

## L1 分类分布
- 剧情/主题: 640
- 演员/角色特征: 17
- 性行为/玩法: 11
- JAV特有子类: 9

## L2 分类 Top 15
- 角色扮演与主题: 640
- 身材特征: 10
- JAV题材: 8
- 特殊玩法: 7
- 熟女相关: 4
- 插入类: 3
- 角色特征: 3
- 口交/手交: 1
- 有码/无码: 1

## Dry Run 汇总
- accepted: 1
- rejected: 676
- edited: 0
- merge_count: 0
- rename_count: 1
- deprecate_count: 0
- categorize_count: 0
- new_rename_rules: 1
- suspected_conflict_or_existing_skip: 0

## 新增规则样例 Top 20
- sm => 调教 (性行为/玩法/特殊玩法)

## 结论
- 该批次在规则命中与简体优先归一化上可稳定工作。
- 仍以 existing_rule 为主；AI建议占比低，说明后续重点应放在扩展业务别名库与L2细化词表。
- 下一步建议: 选取 20 个高频标签做人审 edit_accept，然后再进行一次 write 小样本。
