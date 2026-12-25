"""Trace a GRPO-style training loop on CPU with a tiny causal Transformer.

Run with PyTorch installed:
    python rl_workflow.py
    python rl_workflow.py --profile --check

Reads just the first 8 training and 4 test examples from OpenAI's GSM8K.
For offline use, set GSM8K_DIR to a folder with train.jsonl and test.jsonl.
This is a debugging exercise. It uses centered rewards, no KL penalty,
and a token mean over groups with nonzero reward variance.
The first pass over a fresh batch checks agreement with the sampler.
With --check, this script also compares cached decoding with full replay,
illustrates a wrong log probability and checks gradient accumulation.
"""

import argparse
import json
import os
import random
import re
from contextlib import contextmanager
from decimal import Decimal
from time import perf_counter
from itertools import islice
from pathlib import Path
from urllib.request import urlopen

import torch
from torch import nn
from torch.nn import functional as F
from torch.profiler import record_function

SEED, G, MICRO = 7, 16, 8
MAX_NEW, PAD, EOS = 14, 256, 257
TEMPERATURE, CLIP = 1.0, 0.2
DATA_URL = ("https://raw.githubusercontent.com/openai/grade-school-math/"
            "master/grade_school_math/data/")


def read_split(split, count):
    name = split + ".jsonl"
    folder = os.environ.get("GSM8K_DIR")
    source = (Path(folder) / name).open("rb") if folder else urlopen(
        DATA_URL + name, timeout=30
    )
    with source as f:
        rows = [json.loads(line) for line in islice(f, count)]
    assert len(rows) == count
    return rows


def final_number(text):
    lines = text.strip().splitlines()
    if not lines:
        return None
    match = re.fullmatch(
        r"####\s*([+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)",
        lines[-1].strip(),
    )
    return Decimal(match[1].replace(",", "")) if match else None


def gold_number(row):
    gold = final_number(row["answer"])
    assert gold is not None, "Malformed reference answer"
    return gold


def prompt_ids(question):
    instruction = "Solve the problem. End with a separate line: #### <number>."
    return list((instruction + "\n" + question + "\n").encode())


def decode(action):
    end = action.index(EOS) if EOS in action else len(action)
    return bytes(action[:end]).decode(errors="replace")


def score(action, gold):
    return float(final_number(decode(action)) == gold)


class BytePolicy(nn.Module):
    """One causal attention layer. Each byte is a token. PAD and EOS are distinct."""

    def __init__(self):
        super().__init__()
        d = 48
        self.embed = nn.Embedding(258, d)
        self.pos = nn.Embedding(2048, d)
        self.norm = nn.LayerNorm(d)
        self.qkv = nn.Linear(d, 3 * d)
        self.proj = nn.Linear(d, d)
        self.ff = nn.Sequential(nn.LayerNorm(d), nn.Linear(d, 2 * d),
                                nn.GELU(), nn.Linear(2 * d, d))
        self.head = nn.Sequential(nn.LayerNorm(d), nn.Linear(d, 258))

    def forward(self, ids, cache=None):
        batch, length = ids.shape
        offset = 0 if cache is None else cache[0].size(2)
        pos = offset + torch.arange(length)
        x = self.embed(ids) + self.pos(pos)
        qkv = self.qkv(self.norm(x)).view(batch, length, 3, 4, 12)
        q, k, v = qkv.permute(2, 0, 3, 1, 4).unbind(0)
        if cache is not None:
            k = torch.cat([cache[0], k], dim=2)
            v = torch.cat([cache[1], v], dim=2)
        # Absolute positions matter when queries are shorter than keys.
        visible = torch.arange(k.size(2)) <= pos[:, None]
        y = F.scaled_dot_product_attention(q, k, v, attn_mask=visible)
        x = x + self.proj(y.transpose(1, 2).reshape(batch, length, -1))
        x = x + self.ff(x)
        return self.head(x), (k, v)


def warm_start(policy, rows):
    # Give the tiny policy a chance to emit answers in the required format.
    inputs, labels = [], []
    for row in rows:
        p = prompt_ids(row["question"])
        a = list(("#### " + str(gold_number(row))).encode()) + [EOS]
        inputs.append(torch.tensor((p + a)[:-1]))
        labels.append(torch.tensor([-100] * (len(p) - 1) + a))
    x = nn.utils.rnn.pad_sequence(inputs, batch_first=True, padding_value=PAD)
    y = nn.utils.rnn.pad_sequence(labels, batch_first=True, padding_value=-100)
    warm_opt = torch.optim.Adam(policy.parameters(), lr=0.004)
    for _ in range(32):
        warm_opt.zero_grad(set_to_none=True)
        logits, _ = policy(x)
        F.cross_entropy(logits.transpose(1, 2), y, ignore_index=-100).backward()
        warm_opt.step()
    policy.eval()


def distribution(logits):
    scores = logits.float() / TEMPERATURE
    scores[:, PAD] = -torch.inf
    return scores.log_softmax(-1)


@torch.no_grad()
def prefill(policy, prefix, count):
    # One unpadded prompt. Cache entries are read-only views until the next cat.
    ids = torch.tensor(prefix).unsqueeze(0)
    logits, (k, v) = policy(ids)
    first = logits[:, -1, :].expand(count, -1)
    cache = tuple(t.expand(count, -1, -1, -1) for t in (k, v))
    return first, cache


@torch.no_grad()
def generate(policy, question, count, greedy=False):
    prefix = prompt_ids(question)
    with stage("rl.prefill"):
        logits, cache = prefill(policy, prefix, count)
    alive = torch.ones(count, dtype=torch.bool)
    actions, old_values, active = [], [], []
    with stage("rl.decode"):
        for step in range(MAX_NEW):
            logp = distribution(logits)
            if greedy:
                token = logp.argmax(-1)
            else:
                token = torch.multinomial(logp.exp(), 1).squeeze(1)
            picked = logp.gather(1, token[:, None]).squeeze(1)
            actions.append(token)
            old_values.append(picked)
            active.append(alive)
            alive = alive & token.ne(EOS)
            if not alive.any() or step + 1 == MAX_NEW:
                break
            ids = torch.where(alive, token, PAD)[:, None]
            out, cache = policy(ids, cache)
            logits = out[:, -1, :]

    actions = torch.stack(actions, 1)
    old_values = torch.stack(old_values, 1)
    lengths = torch.stack(active, 1).sum(1).tolist()
    return [(prefix, actions[i, :n].tolist(), old_values[i, :n].clone())
            for i, n in enumerate(lengths)]


# Timing whole CPU stages avoids collecting every individual tensor operation.
timings = {}


@contextmanager
def stage(name):
    with record_function(name):
        start = perf_counter()
        yield
        timings.setdefault(name, []).append(perf_counter() - start)


def collect(policy, rows, show_example=False):
    samples, all_rewards, lengths = [], [], []
    for row in rows:
        group = generate(policy, row["question"], G)
        with stage("rl.score"):
            gold = gold_number(row)
            rewards = torch.tensor([score(a, gold) for _, a, _ in group])
            all_rewards.extend(rewards.tolist())
            lengths.extend(len(a) for _, a, _ in group)
            adv = rewards - rewards.mean()
            if adv.abs().max() == 0:
                continue
            if show_example and not samples:
                print(f"gold={gold}  correct={int(rewards.sum())}/{len(group)}")
                for i in (rewards.argmax().item(), rewards.argmin().item()):
                    print(f"{decode(group[i][1])!r}  reward={rewards[i]:.0f}"
                          f"  advantage={adv[i]:+.3f}")
            for (prefix, action, old), value in zip(group, adv.tolist()):
                samples.append((prefix, action, old, value))
    print(f"responses={len(lengths)}  generated_tokens={sum(lengths)}"
          f"  reward={sum(all_rewards)/len(lengths):.4f}"
          f"  kept={len(samples)}  update_tokens={sum(len(s[1]) for s in samples)}")
    return samples


def pack(samples):
    width = max(len(p) + len(a) - 1 for p, a, _, _ in samples)
    shape = (len(samples), width)
    ids = torch.full(shape, PAD, dtype=torch.long)
    targets = torch.full_like(ids, PAD)
    mask = torch.zeros(shape, dtype=torch.bool)
    old, advantage = torch.zeros(shape), torch.zeros(shape)
    for i, (prefix, action, lp, value) in enumerate(samples):
        seq = torch.tensor(prefix + action)
        n = len(seq) - 1
        begin = len(prefix) - 1
        ids[i, :n], targets[i, :n] = seq[:-1], seq[1:]
        mask[i, begin:n] = True
        old[i, begin:n] = lp
        advantage[i, begin:n] = value
        assert targets[i, mask[i]].tolist() == action
        assert len(action) == len(lp)
        assert EOS not in action[:-1] and PAD not in action
    return ids, targets, mask, old, advantage


def token_objective(policy, chunk):
    ids, targets, mask, old, advantage = pack(chunk)
    logits, _ = policy(ids)
    logp = distribution(logits[mask])
    new_lp = logp.gather(1, targets[mask][:, None]).squeeze(1)
    old_lp = old[mask].detach()
    assert new_lp.shape == old_lp.shape and new_lp.ndim == 1
    assert new_lp.requires_grad and not old_lp.requires_grad
    ratio = (new_lp - old_lp).exp()
    assert torch.isfinite(ratio).all()
    a = advantage[mask]
    raw = ratio * a
    bounded = ratio.clamp(1 - CLIP, 1 + CLIP) * a
    loss_sum = -torch.minimum(raw, bounded).sum()
    with torch.no_grad():
        drift = (ratio - 1).abs().max().item()
        hits = (bounded < raw).sum().item()
    return loss_sum, drift, hits


def update_once(policy, samples, optimizer, fresh):
    tokens = sum(len(a) for _, a, _, _ in samples)
    optimizer.zero_grad(set_to_none=True)
    total_loss, max_drift, clip_hits = 0.0, 0.0, 0
    for left in range(0, len(samples), MICRO):
        chunk = samples[left:left + MICRO]
        chunk_sum, drift, hits = token_objective(policy, chunk)
        loss = chunk_sum / tokens
        loss.backward()
        total_loss += loss.detach().item()
        max_drift = max(max_drift, drift)
        clip_hits += hits
    if fresh:
        assert max_drift < 2e-4, f"fresh ratio drift: {max_drift:.6g}"
    norm = nn.utils.clip_grad_norm_(policy.parameters(), 1.0, error_if_nonfinite=True)
    optimizer.step()
    return total_loss, max_drift, clip_hits / tokens, float(norm)


@torch.no_grad()
def check_rollout(policy, batch):
    """Replay one response one token at a time and with a full prefix."""
    def label(token):
        return "<EOS>" if token == EOS else decode([token])

    prefix, action, saved, value = next(s for s in batch if s[3] > 0)
    logits, cache = prefill(policy, prefix, 1)
    print(f"replay={decode(action)!r}  prefix={len(prefix)}  actions={len(action)}"
          f"  advantage={value:+.3f}  KV shape={tuple(cache[0].shape)}")
    max_diff = 0.0
    for i, token in enumerate(action):
        assert cache[0].size(2) == len(prefix) + i
        ids = torch.tensor([prefix + action[:i]])
        full, _ = policy(ids)
        expected = full[:, -1, :]
        torch.testing.assert_close(logits, expected, rtol=1e-5, atol=1e-5)
        max_diff = max(max_diff, (logits - expected).abs().max().item())
        lp = distribution(logits)[0]
        torch.testing.assert_close(lp[token], saved[i], rtol=1e-5, atol=1e-5)
        best = int(lp.argmax())
        if token != best:
            # This is a simulated bug. The real sampler keeps the chosen token.
            print(f"  action {i+1}  drew={label(token)!r} p={lp[token].exp():.5f}"
                  f"  top={label(best)!r} p={lp[best].exp():.5f}"
                  f"  wrong ratio={(lp[token]-lp[best]).exp():.5f}")
        if token == EOS:
            break
        out, cache = policy(torch.tensor([[token]]), cache)
        logits = out[:, -1, :]
    print(f"max cached vs full logit difference={max_diff:.3g}")


def check_gradients(policy, batch):
    # Use the very same rollout throughout. No optimizer steps in this check.
    tokens = sum(len(a) for _, a, _, _ in batch)
    positive = sum(len(a) for _, a, _, value in batch if value > 0)
    print(f"positive tokens={positive}  negative tokens={tokens - positive}")

    def gradient(size, reset_inside=False):
        policy.zero_grad(set_to_none=True)
        for i in range(0, len(batch), size):
            if reset_inside:
                policy.zero_grad(set_to_none=True)  # Intentional bug for comparison.
            total, _, _ = token_objective(policy, batch[i:i + size])
            (total / tokens).backward()
        return torch.cat([p.grad.flatten() for p in policy.parameters()])

    ref = gradient(len(batch))
    for size in (MICRO, 3):
        split = gradient(size)
        delta = (ref - split).abs().max().item()
        print(f"microbatch={size}  max gradient difference={delta:.3g}")
        torch.testing.assert_close(ref, split, atol=1e-6, rtol=1e-5)
    broken = gradient(MICRO, reset_inside=True)
    print(f"reset inside loop  max gradient difference={(ref - broken).abs().max():.3g}")
    policy.zero_grad(set_to_none=True)


def train(policy, train_rows, check=False):
    optimizer = torch.optim.AdamW(policy.parameters(), lr=0.0015, weight_decay=0.0)
    order = list(train_rows)
    random.Random(SEED).shuffle(order)
    step = 0
    for start in range(0, len(order), 2):
        rows = order[start:start + 2]
        print(f"\nBatch {1 + start // 2} sampled at RL step {step}")
        batch = collect(policy, rows, show_example=(start == 0))
        if not batch:
            print("Skip update. Rewards tied within each group.")
            continue
        if check and step == 0:
            check_rollout(policy, batch)
            check_gradients(policy, batch)
        for k in range(3):
            with stage("rl.update"):
                metrics = update_once(policy, batch, optimizer, fresh=(k == 0))
            step += 1
            loss, drift, clipped, norm = metrics
            print(f"  pass={k+1}  loss={loss:+.4f}  max|r-1|={drift:.6f}"
                  f"  clipped={clipped:.1%}  grad_norm={norm:.4f}")
    print(f"\nRL optimizer steps = {step}")


def main(measure=False, check=False):
    torch.set_num_threads(1)
    torch.manual_seed(SEED)
    train_rows = read_split("train", 8)
    test_rows = read_split("test", 4)
    assert {r["question"] for r in train_rows}.isdisjoint(r["question"] for r in test_rows)
    policy = BytePolicy()
    warm_start(policy, train_rows)
    timings.clear()
    train(policy, train_rows, check)
    if measure:
        print("\nCPU wall time by stage, excluding warm start and test")
        for name, durations in timings.items():
            print(f"{name:14} {len(durations)} calls  {sum(durations) * 1000:.2f} ms")
    correct = 0
    for row in test_rows:
        _, action, _ = generate(policy, row["question"], 1, greedy=True)[0]
        correct += int(score(action, gold_number(row)))
    print(f"Greedy test exact match = {correct}/{len(test_rows)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", action="store_true", help="Profile the CPU RL loop")
    parser.add_argument("--check", action="store_true", help="Check cache, sampled tokens and gradients")
    args = parser.parse_args()
    main(args.profile, args.check)
