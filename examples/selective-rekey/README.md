# 用选择性 ReKey 学习招聘活动抽取提示

这个独立的离线示例比较同一个 Qwen2.5 模型的三种输出：基础提示、带额外说明的教师提示、去掉额外说明但加载 MLP 编辑的学生。只提取 ChanceKit 的三个活动字段，不接入桌面应用，不读取 QQ 数据，不修改模型文件。

脚本参考 [BaseRSI 的 ReGap / ReKey](https://arxiv.org/abs/2611.24578)，演示一次有监督的选择性写入。它在相同回答上比较两种提示的逐层激活，拟合低秩更新，并在推理期间临时挂载。用标注数组的完整匹配判定一条消息是否正确，活动顺序也参与比较。

| 基础模型 | 教师 | 回归权重 | 更新目标 |
|---|---|---:|---|
| 错 | 对 | 3 | 学习教师的变化 |
| 对 | 对 | 0.5 | 学习教师的变化 |
| 任意 | 错 | 1 | 回放基础模型自己的回答，约束更新接近零 |

## 运行

在本目录使用 Python 3.11、支持 BF16 的 NVIDIA GPU 和本地 Qwen2.5-7B-Instruct 目录。以下版本在 24 GB 显存的设备上验证过。模型只从本地加载。

```sh
python -m pip install torch==2.5.1 transformers==4.46.3 accelerate==1.1.1
model=/path/to/Qwen2.5-7B-Instruct
cat > fit.jsonl <<'DATA'
{"sentAt":"2026-10-10","text":"秋招网申10月15日至11月9日开放","activities":[{"type":"其他","startDate":"2026-10-15","endDate":"2026-11-09"}]}
{"sentAt":"2026-10-10","text":"扫码进10月20日宣讲会交流群","activities":[]}
{"sentAt":"2026-10-10","text":"明天下午两点笔试","activities":[{"type":"笔试","startDate":"2026-10-11","endDate":null}]}
{"sentAt":"2026-10-03","text":"【云川软件】校招网申时间 10月8日—10月25日，招测试工程师。","activities":[{"type":"其他","startDate":"2026-10-08","endDate":"2026-10-25"}]}
{"sentAt":"2026-09-12","text":"【青石电子】网申时间 9月15日—10月1日，欢迎投递。","activities":[{"type":"其他","startDate":"2026-09-15","endDate":"2026-10-01"}]}
DATA
cat > query.jsonl <<'DATA'
{"sentAt":"2026-10-10","text":"【星河科技】秋招网申时间 10月18日—11月12日，招后端开发。"}

{"sentAt":"2026-10-10","text":"明天下午两点笔试。"}
DATA
python rekey.py "$model" fit.jsonl query.jsonl
```

两个文件均为 UTF-8 JSONL，每个非空行包含一个 JSON 对象。脚本只拟合一次，按查询顺序每条输出一行 JSON。

输出的 `base`、`teacher`、`student` 分别对应三种设置。`[]` 表示没有活动，无法解析的回答返回 `null`。加 `--plain` 可对照等权重写入；加 `--strength 0` 应使学生输出与基础模型相同。退出后不保留编辑。

在本目录运行 `python -m unittest -v` 可离线验证保护分支和多行查询，无需 GPU 或模型权重。

示例仅用于检查流程。实际评估请使用独立的合成样本，同时检查网申日期是否完整、交流群通知是否被误建为日程。拟合会缓存逐层激活，内存开销随消息数和回答长度增长。
