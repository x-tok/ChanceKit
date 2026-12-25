"""Offline regression tests. Run with python -m unittest in this directory."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import torch
from transformers import Qwen2Config, Qwen2ForCausalLM

import rekey


class ReKeyTests(unittest.TestCase):
    def test_protection_replays_base_answer_after_divergence(self):
        gold = [{"type": "笔试", "startDate": "2026-10-11", "endDate": None}]
        prompt = torch.tensor([1, 2])
        base_span = torch.tensor([3, 4, 5, 6])
        teacher_span = torch.tensor([3, 7])
        model = Qwen2ForCausalLM(Qwen2Config(
            vocab_size=16, hidden_size=16, intermediate_size=32,
            num_hidden_layers=1, num_attention_heads=2, num_key_value_heads=1,
        )).eval()
        answers = [(gold, prompt, base_span), ([], prompt, teacher_span)]
        with (
            patch.object(rekey, "predict", side_effect=answers),
            patch.object(rekey, "replay", wraps=rekey.replay) as replay,
        ):
            [(x, gap, _, weights)] = rekey.collect(model, None, {"activities": gold}, plain=False)
        replay.assert_called_once()
        self.assertTrue(torch.equal(replay.call_args.args[2], base_span))
        self.assertEqual(x.shape, (len(base_span), model.config.hidden_size))
        self.assertTrue(torch.equal(gap, torch.zeros_like(x)))
        self.assertTrue(torch.equal(weights, torch.ones(len(base_span))))

    def test_queries_share_one_fit_and_skip_blank_lines(self):
        model = SimpleNamespace(config=SimpleNamespace(model_type="qwen2"),
                                model=SimpleNamespace(layers=[None]), device="cpu")
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            fit, query = Path(tmp) / "fit.jsonl", Path(tmp) / "query.jsonl"
            fit.write_text('{}\n', encoding="utf-8")
            query.write_text('{"text":"甲"}\n  \n{"text":"乙"}\n', encoding="utf-8")
            with (
                patch("sys.argv", ["rekey.py", tmp, str(fit), str(query)]),
                patch.object(rekey.AutoTokenizer, "from_pretrained"),
                patch.object(rekey.AutoModelForCausalLM, "from_pretrained") as load,
                patch.object(rekey, "collect", return_value=[None]),
                patch.object(rekey, "fit_layer") as fit_layer,
                patch.object(rekey, "edited"),
                patch.object(rekey, "predict", side_effect=lambda m, t, row, *args: (row["text"],)),
                redirect_stdout(output),
            ):
                load.return_value.eval.return_value = model
                rekey.main()
        fit_layer.assert_called_once()
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()],
                         [dict(base=s, teacher=s, student=s) for s in ("甲", "乙")])
