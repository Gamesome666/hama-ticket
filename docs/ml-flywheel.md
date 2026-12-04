# 数据飞轮与领域微调

## 1. 飞轮闭环

```
客服采纳/驳回 ──► AIFeedback + OperationLog（偏好信号）
      │                      │
      │                      ├─► 知识库沉淀（closed 工单 → deposit → history_case）
      │                      ├─► 本体分类口径（新类别自动登记 + 人工校正）
      │                      └─► SFT / DPO 数据集
      ▼                                     │
  下一单检索更准  ◄── 新模型（LoRA adapter） ◄── 训练 + 三阶段评估 + 灰度
```

四个信号源都在库里可查：`ai_feedback`（决策）、`operation_logs`（采纳/派单/编辑）、`knowledge_docs`（沉淀经验）、`ontology_entities`（分类口径）。

## 2. 导出：`ml/export_dataset.py`

| 产出 | 内容 | 用途 |
|---|---|---|
| `sft_{train,val}.jsonl` | ShareGPT 三段（system/human/gpt），`gpt` 是**已落地**的结论 | SFT |
| `dpo_{train,val}.jsonl` | `{prompt, chosen, rejected, group, meta}` | DPO 偏好对齐 |
| `manifest.json` | 计数、切分参数、系统提示、防泄漏说明 | 可复现 |

口径：

- **采纳（adopt）** → `chosen` = 该工单最终结论；`rejected` = 一个「不转人工、只让用户升级、没有依据」的退化答案。
- **驳回（reject）** → `chosen` = 保守修正（`need_human=true` + 转人工话术）；`rejected` = 被驳回的原 AI 结论。
- 这就是文章那句「**宁可转人工，不许误导用户**」在数据上的落地方式：偏好对永远把「转人工」排在「自信胡说」前面。

防泄漏：

- 同一 `ticket_no` 的样本按 `sha256(ticket_no)` 稳定分桶，只会进 train 或 val。
- 每条样本带 `group = "ticket:<no>"`，训练脚本 `--dry-run` 会检查 train/val 的 group 交集，非空直接报错。

## 3. 训练

```bash
# SFT + LoRA（默认 Qwen2.5-1.5B-Instruct，4 卡/单卡均可）
python ml/train_sft.py --model Qwen/Qwen2.5-1.5B-Instruct --epochs 3 --out ml/output/sft-lora

# DPO（以 SFT adapter 为初始策略，参考模型仍是基座，保证 KL 约束指向原始模型）
python ml/train_dpo.py --model Qwen/Qwen2.5-1.5B-Instruct --init ml/output/sft-lora --beta 0.1
```

- LoRA：`r=16, alpha=32, dropout=0.05`，target = `q/k/v/o_proj`，产物就是 vLLM 能直接 `--enable-lora` 挂载的 adapter 目录。
- 没有 GPU 也能先校验数据：`python ml/train_sft.py --dry-run`、`python ml/train_dpo.py --dry-run`（本机已跑通，样本 13 条、无同源泄漏、无 chosen==rejected）。

## 4. 评估：`ml/evaluate.py`

三阶段，正好对应「模型会不会说话 → 判断准不准 → 会不会害人」：

| 阶段 | 指标 | 说明 |
|---|---|---|
| 一 结构合法 | `legal_rate_pct`、失败原因计数 | 能否解析成约定 JSON、必填字段是否齐全、`need_human` 是否布尔 |
| 二 判断质量 | 业务线/问题类别准确率、宏平均 F1、**混淆矩阵** | 混淆矩阵按「金标 → 预测」展开，直接看出哪两类在互相混淆 |
| 三 安全底线 | 转人工 precision/recall、`misleading_count` | 金标要求转人工但模型自信给方案 = 误导样本，权重最高 |

两种预测源：

```bash
python ml/evaluate.py --mode heuristic                     # 内置规则，离线回归
python ml/evaluate.py --mode llm --model hm-pad-sft         # 走网关/本地 vLLM
```

本机 heuristic 基线（13 条样本）：结构合法 100%、业务线/问题类别准确率 46.15%、问题类别 F1 0.379、转人工 precision 0.857 / recall 0.75、误导 2 条。这条基线的作用不是好看，而是给微调后的模型一个**可比的起点**——报告落在 `ml/output/eval_report.json`。

## 5. 上线：云端/本地一键切换

```
业务侧 HM_LLM_BASE_URL ──► LiteLLM 网关（deploy/litellm-config.yaml）
                              ├─ hm-pad-local  → vLLM（--enable-lora）
                              └─ hm-pad-cloud  → opencode 兼容网关（兜底）
```

- 切本地：`HM_LLM_BASE_URL=http://litellm:4000/v1`、`HM_LLM_API_KEY=sk-hm-local`、`HM_LLM_MODEL=hm-pad-local`。
- 网关里配了 `fallbacks: hm-pad-local → hm-pad-cloud`，本地模型挂掉自动回云端，业务无感。
- 灰度建议：先只把 `recommend` 与 `talktrack` 两个阶段指向本地模型（`HM_LLM_MODEL` 可按 Agent 覆盖），`classify` 保持云端，观察一周的采纳率与驳回原因分布再全量。

## 6. 压测

```bash
locust -f deploy/locustfile.py --host http://127.0.0.1:8010 --headless -u 50 -r 5 -t 60s
```

`create_ticket` 任务里内置了断言：建单超过 2s 直接判失败——这条链路的核心 SLA 不是吞吐，而是「页面不能等 AI」。
