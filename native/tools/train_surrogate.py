"""native/tools/train_surrogate.py — 局外胜率代理模型 V(TeamA, TeamB) 采样与训练 CLI。

子命令：
  1. `sample`: 用 RustBattleEnv + 冻结局内 PPO 权重批量采样对战胜率 → `.jsonl`
     示例：
     .\\env\\python.exe native/tools/train_surrogate.py sample \\
       --model checkpoints/overnight_7m_legacy_pfsp_strong_part3_rust/model_best.pt \\
       --out data/teambuilder/surrogate_train.jsonl --matchups 500 --games 8 --split train

  2. `train`: 在 `.jsonl` 上训练对称交叉注意力代理模型并输出验证指标（MAE/RMSE/Spearman/方向准确率）
     示例：
     .\\env\\python.exe native/tools/train_surrogate.py train \\
       --train-data data/teambuilder/surrogate_train.jsonl \\
       --val-data data/teambuilder/surrogate_holdout.jsonl \\
       --out checkpoints/teambuilder/surrogate_v1.pt --epochs 30
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from backend.ai.teambuilder.encoding import TeamBuildVocab, encode_team  # noqa: E402
from backend.ai.teambuilder.sampler import sample_matchup_dataset  # noqa: E402
from backend.ai.teambuilder.surrogate import (  # noqa: E402
    SurrogateConfig,
    TeamMatchupSurrogate,
    collate_encoded_teams,
    compute_surrogate_metrics,
)
from backend.sim.factory import SimFactory  # noqa: E402


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _preencode_rows(
    rows: list[dict[str, Any]],
    vocab: TeamBuildVocab,
    factory: SimFactory,
) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        out.append({
            "enc_a": encode_team(r["team_a"], vocab, factory),
            "enc_b": encode_team(r["team_b"], vocab, factory),
            "target": float(r["win_rate_a"]),
            "weight": float(r.get("num_games", 8)),
        })
    return out


def _eval_loader(
    model: TeamMatchupSurrogate,
    data: list[dict[str, Any]],
    batch_size: int,
    device: str,
) -> tuple[float, dict[str, float]]:
    model.eval()
    preds_all: list[np.ndarray] = []
    targets_all: list[np.ndarray] = []
    loss_sum = 0.0
    n_sum = 0
    with torch.no_grad():
        for i in range(0, len(data), batch_size):
            batch = data[i : i + batch_size]
            ta = collate_encoded_teams([x["enc_a"] for x in batch], device)
            tb = collate_encoded_teams([x["enc_b"] for x in batch], device)
            y = torch.tensor([x["target"] for x in batch], dtype=torch.float32, device=device)
            logits = model.forward_logits(ta, tb)
            loss = F.binary_cross_entropy_with_logits(logits, y)
            loss_sum += float(loss.item()) * len(batch)
            n_sum += len(batch)
            preds_all.append(torch.sigmoid(logits).cpu().numpy())
            targets_all.append(y.cpu().numpy())
    if not preds_all:
        return 0.0, compute_surrogate_metrics(np.array([]), np.array([]))
    preds = np.concatenate(preds_all)
    targets = np.concatenate(targets_all)
    return loss_sum / max(1, n_sum), compute_surrogate_metrics(preds, targets)


def cmd_sample(args: argparse.Namespace) -> int:
    stats = sample_matchup_dataset(
        args.out,
        model_path=args.model,
        num_matchups=args.matchups,
        games_per_matchup=args.games,
        split=args.split,
        device=args.device,
        seed=args.seed,
        max_turns=args.max_turns,
        tier1_only=not args.all_tiers,
        log_every=args.log_every,
        num_envs=args.num_envs,
    )
    print("采样完成:", json.dumps(stats, ensure_ascii=False))
    return 0


def cmd_train(args: argparse.Namespace) -> int:
    device = args.device
    if device == "cuda" and not torch.cuda.is_available():
        device = "cpu"

    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)

    factory = SimFactory()
    vocab = TeamBuildVocab.build_default(factory)
    raw_train = _load_jsonl(Path(args.train_data))
    if not raw_train:
        raise ValueError(f"Empty training file: {args.train_data}")

    if args.val_data:
        raw_val = _load_jsonl(Path(args.val_data))
    else:
        # 85/15 随机切分（建议正式评估时单独提供 holdout jsonl）
        shuffled = list(raw_train)
        rng.shuffle(shuffled)
        cut = max(1, int(len(shuffled) * 0.85))
        raw_train, raw_val = shuffled[:cut], shuffled[cut:]

    train_enc = _preencode_rows(raw_train, vocab, factory)
    val_enc = _preencode_rows(raw_val, vocab, factory)
    print(f"加载完成: train={len(train_enc)}, val={len(val_enc)}, device={device}")

    cfg = SurrogateConfig(
        num_species=vocab.num_species,
        num_skills=vocab.num_skills,
        num_bloodlines=vocab.num_bloodlines,
        d_model=args.d_model,
        n_heads=args.n_heads,
        intra_layers=args.intra_layers,
        cross_layers=args.cross_layers,
        dropout=args.dropout,
        id_dropout=args.id_dropout,
    )
    model = TeamMatchupSurrogate(cfg).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, args.epochs))

    best_val_loss = float("inf")
    best_metrics: dict[str, Any] = {}
    out_path = Path(args.out)

    for epoch in range(1, args.epochs + 1):
        model.train()
        order = list(range(len(train_enc)))
        rng.shuffle(order)
        tr_loss_sum = 0.0
        tr_n = 0

        for i in range(0, len(order), args.batch_size):
            idxs = order[i : i + args.batch_size]
            batch = [train_enc[k] for k in idxs]
            # 随机翻转 A/B 增强（配合反对称架构确保梯度数值对称）
            enc_a_list, enc_b_list, y_list, w_list = [], [], [], []
            for x in batch:
                if rng.random() < 0.5:
                    enc_a_list.append(x["enc_a"])
                    enc_b_list.append(x["enc_b"])
                    y_list.append(x["target"])
                else:
                    enc_a_list.append(x["enc_b"])
                    enc_b_list.append(x["enc_a"])
                    y_list.append(1.0 - x["target"])
                w_list.append(x["weight"])

            ta = collate_encoded_teams(enc_a_list, device)
            tb = collate_encoded_teams(enc_b_list, device)
            y = torch.tensor(y_list, dtype=torch.float32, device=device)
            if args.label_smoothing > 0.0:
                eps = float(args.label_smoothing)
                y = y * (1.0 - eps) + 0.5 * eps
            w = torch.tensor(w_list, dtype=torch.float32, device=device)
            w = w / w.mean().clamp_min(1e-6)

            logits = model.forward_logits(ta, tb)
            loss_vec = F.binary_cross_entropy_with_logits(logits, y, reduction="none")
            loss = (loss_vec * w).mean()

            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            tr_loss_sum += float(loss.item()) * len(batch)
            tr_n += len(batch)

        scheduler.step()
        tr_loss = tr_loss_sum / max(1, tr_n)
        val_loss, val_m = _eval_loader(model, val_enc, args.batch_size, device)

        marker = ""
        if val_loss < best_val_loss:
            best_val_loss = val_loss
            best_metrics = {"epoch": epoch, "val_loss": round(val_loss, 4), **val_m}
            model.save(out_path, vocab, extra={"best_metrics": best_metrics})
            marker = " *best*"

        if epoch == 1 or epoch % 5 == 0 or epoch == args.epochs or marker:
            print(
                f"epoch {epoch:3d}/{args.epochs} | tr_bce={tr_loss:.4f} | "
                f"val_bce={val_loss:.4f} mae={val_m['mae']:.4f} "
                f"spearman={val_m['spearman']:.4f} dir_acc={val_m['dir_acc']:.3f}{marker}",
                flush=True,
            )

    print("训练完成，最优验证指标:", json.dumps(best_metrics, ensure_ascii=False))
    print(f"权重已保存 → {out_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="局外胜率代理模型采样与训练工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_s = sub.add_parser("sample", help="用 Rust 引擎批量采样对战胜率")
    p_s.add_argument("--model", required=True, help="冻结局内 SpireBattleNet 权重路径")
    p_s.add_argument("--out", required=True, help="输出 .jsonl 路径")
    p_s.add_argument("--matchups", type=int, default=200)
    p_s.add_argument("--games", type=int, default=8)
    p_s.add_argument("--num-envs", type=int, default=32, help="并发 Rust 环境数（A/B 双方合批 GPU 推理）")
    p_s.add_argument("--split", choices=["train", "holdout"], default="train")
    p_s.add_argument("--device", default="cuda")
    p_s.add_argument("--seed", type=int, default=42)
    p_s.add_argument("--max-turns", type=int, default=80)
    p_s.add_argument("--all-tiers", action="store_true", help="包含 tier2 精灵")
    p_s.add_argument("--log-every", type=int, default=10)

    p_t = sub.add_parser("train", help="训练胜率代理模型 V(TeamA, TeamB)")
    p_t.add_argument("--train-data", required=True)
    p_t.add_argument("--val-data", default="")
    p_t.add_argument("--out", required=True)
    p_t.add_argument("--epochs", type=int, default=30)
    p_t.add_argument("--batch-size", type=int, default=64)
    p_t.add_argument("--lr", type=float, default=3e-4)
    p_t.add_argument("--weight-decay", type=float, default=1e-2)
    p_t.add_argument("--d-model", type=int, default=128)
    p_t.add_argument("--n-heads", type=int, default=4)
    p_t.add_argument("--intra-layers", type=int, default=2)
    p_t.add_argument("--cross-layers", type=int, default=2)
    p_t.add_argument("--dropout", type=float, default=0.2)
    p_t.add_argument("--id-dropout", type=float, default=0.15, help="训练时随机置空 species/skill ID 的概率")
    p_t.add_argument("--label-smoothing", type=float, default=0.04, help="训练胜率标签平滑系数")
    p_t.add_argument("--device", default="cuda")
    p_t.add_argument("--seed", type=int, default=42)

    args = parser.parse_args()
    return cmd_sample(args) if args.cmd == "sample" else cmd_train(args)


if __name__ == "__main__":
    raise SystemExit(main())
