"""Offline Qwen2.5 example: selective ReGap/ReKey for recruitment messages."""

import argparse
import json
from contextlib import contextmanager
from pathlib import Path

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

TASK = """从招聘群消息提取活动，只输出 JSON 数组。每项仅含 type、startDate、endDate。
type 取宣讲会、双选会、招聘会、面试、笔试或其他。日期用 YYYY-MM-DD，未知日期填 null，单日活动的
结束日期填 null。没有活动时输出 []。"""
HINT = """网申或报名有明确起止日期时提为其他，两个日期都保留。
只有简历投递截止日的岗位推广、仅邀请扫码加入宣讲交流群的消息不创建活动。
例如“网申时间 3月2日—3月20日”对应 startDate 为 3月2日，endDate 为 3月20日。"""


def predict(model, tokenizer, row, hint=""):
    messages = [
        {"role": "system", "content": TASK + hint},
        {"role": "user", "content": f"北京时间 {row['sentAt']}\n{row['text']}"},
    ]
    core = tokenizer.apply_chat_template(messages, add_generation_prompt=False)
    ids = tokenizer.apply_chat_template(messages, add_generation_prompt=True)
    if ids[:len(core)] != core or len(ids) == len(core):
        raise ValueError("Expected an appended assistant prefix")
    x = torch.tensor([ids], device=model.device)
    y = model.generate(x, attention_mask=torch.ones_like(x), do_sample=False,
                       max_new_tokens=256, pad_token_id=tokenizer.eos_token_id,
                       temperature=None, top_k=None, top_p=None)[0, len(ids):]
    try:
        result = json.loads(tokenizer.decode(y, skip_special_tokens=True))
    except ValueError:
        result = None
    return result, x[0, :len(core)], torch.cat((x[0, len(core):], y))


def replay(model, prompt, span):
    # Include the shared assistant prefix in the supervised span, even for token 1.
    states = model.model(torch.cat((prompt, span))[None], use_cache=False,
                         output_hidden_states=True).hidden_states
    return states[:-1]  # inputs to decoder layers, excluding the final normalized state


def block(model, layer, states):
    pos = torch.arange(states.shape[1], device=states.device)[None]
    pe = model.model.rotary_emb(states, pos)
    inputs = []
    hook = layer.mlp.register_forward_pre_hook(lambda _, args: inputs.append(args[0]))
    try:
        output = layer(states, position_ids=pos, position_embeddings=pe)[0]
    finally:
        hook.remove()
    return output[0], inputs[0][0]


def collect(model, tokenizer, row, plain):
    base, prompt, base_span = predict(model, tokenizer, row)
    teacher, extra, teacher_span = predict(model, tokenizer, row, "\n" + HINT)
    gold = row["activities"]
    if not isinstance(gold, list):
        raise ValueError("activities must be a labeled array")
    protect = not plain and teacher != gold
    weight = 1.0 if plain or protect else (0.5 if base == gold else 3.0)
    # Protect the base trajectory even after the two answers diverge.
    span = base_span if protect else teacher_span
    student = replay(model, prompt, span)
    target = None if protect else replay(model, extra, span)
    p = len(prompt)
    sampled = torch.randperm(p, device=prompt.device)[:48]
    for i, layer in enumerate(model.model.layers):
        _, x = block(model, layer, student[i])
        negatives = x[sampled].cpu()
        if protect:
            gap = torch.zeros_like(x[p:], dtype=torch.float32)
        else:
            # Hold the teacher answer states fixed and swap only the prompt states.
            original, _ = block(model, layer, target[i])
            mixed = torch.cat((student[i][:, :p], target[i][:, len(extra):]), dim=1)
            changed, x = block(model, layer, mixed)
            gap = original[len(extra):].float() - changed[p:].float()
        yield x[p:].cpu().contiguous(), gap.cpu(), negatives, torch.full((len(span),), weight)


def fit_layer(rows, device, rank=64):
    x, gap, neg, w = (torch.cat(col).to(device, torch.float32) for col in zip(*rows))
    w = w / w.mean()
    mu = (x * w[:, None]).mean(0)
    bias = (gap * w[:, None]).mean(0)
    m = mu / mu.norm()
    centered = (x - (x @ m)[:, None] * m) * w.sqrt()[:, None]

    def ridge(a, b, alpha):
        a = a + alpha * a.diagonal().mean() * torch.eye(len(a), device=device)
        return torch.cholesky_solve(b, torch.linalg.cholesky(a))

    gram = centered.T @ centered
    coeff = ridge(gram, centered.T @ ((gap - bias) * w.sqrt()[:, None]), 0.1)
    # Top right singular directions of the fitted changes, via a smaller eigensystem.
    cov = coeff.T @ gram @ coeff
    q = torch.randn(len(mu), rank + 32, device=device)
    for _ in range(3):
        q = torch.linalg.qr(cov @ q, mode="reduced").Q
    small = q.T @ cov @ q
    write = q @ torch.linalg.eigh((small + small.T) / 2).eigenvectors[:, -rank:]
    read = coeff @ write
    read = read - m[:, None] * (m @ read)[None, :]
    gate = ridge(x.T @ x / len(x) + neg.T @ neg / len(neg), x.mean(0)[:, None], 0.001)
    return gate, mu / (mu @ mu), bias, read, write


@contextmanager
def edited(model, edits, strength):
    def make_hook(params):
        gate, mean, bias, read, write = params

        def apply(_, args, output):
            x = args[0].float()
            z = x @ gate
            delta = (x @ mean).unsqueeze(-1) * bias + (x @ read) @ write.T
            return output + (strength * z * torch.sigmoid(8 * z) * delta).to(output.dtype)

        return apply

    hooks = []
    try:
        for layer, params in zip(model.model.layers, edits, strict=True):
            hooks.append(layer.mlp.register_forward_hook(make_hook(params)))
        yield
    finally:
        for hook in hooks:
            hook.remove()


def read_jsonl(path):
    with path.open(encoding="utf-8") as source:
        for line in source:
            if line.strip():
                yield json.loads(line)


@torch.inference_mode()
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("model", type=Path)
    parser.add_argument("fit", type=Path)
    parser.add_argument("query", type=Path)
    parser.add_argument("--plain", action="store_true")
    parser.add_argument("--strength", type=float, default=1.0)
    args = parser.parse_args()
    torch.manual_seed(2468)
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(
        args.model, local_files_only=True, attn_implementation="sdpa",
        torch_dtype=torch.bfloat16, device_map="cuda",
    ).eval()
    if model.config.model_type != "qwen2":
        raise ValueError("Expected a Qwen2.5 text model")
    layers = [[] for _ in model.model.layers]
    for row in read_jsonl(args.fit):
        pairs = collect(model, tokenizer, row, args.plain)
        for rows, pair in zip(layers, pairs, strict=True):
            rows.append(pair)
    if not layers[0]:
        raise ValueError("Empty fitting set")
    edits = [fit_layer(rows, model.device) for rows in layers]
    for query in read_jsonl(args.query):
        base = predict(model, tokenizer, query)[0]
        teacher = predict(model, tokenizer, query, "\n" + HINT)[0]
        with edited(model, edits, args.strength):
            student = predict(model, tokenizer, query)[0]
        print(json.dumps(dict(base=base, teacher=teacher, student=student), ensure_ascii=False))


if __name__ == "__main__":
    main()
