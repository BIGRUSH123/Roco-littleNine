"""native/tools/train_surrogate.py — 局外胜率代理模型 V(TeamA, TeamB) 采样与训练 CLI。

子命令：
  1. `sample`: 用 RustBattleEnv + 冻结局内 PPO 权重批量采样宏观对战胜率 → `.jsonl`
  2. `sample-cultivation`: 用 CRN（共用随机种子）采样「锁死 6 宠单点培养改动」配对数据 → `.jsonl`
  3. `train`: 联合训练对称交叉注意力代理模型（宏观 BCE + 精细培养 Pairwise Delta Loss），
              支持热启动 `--init-from`、多文件训练（逗号分隔）与盲测 `holdout` + 精细培养双指标评估。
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
import torch.nn.functional as F  # noqa: N812

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from backend.ai.teambuilder.encoding import TeamBuildVocab, encode_team  # noqa: E402
from backend.ai.teambuilder.sampler import (  # noqa: E402
    sample_cultivation_pairs_dataset,
    sample_matchup_dataset,
)
from backend.ai.teambuilder.surrogate import (  # noqa: E402
    SurrogateConfig,
    TeamMatchupSurrogate,
    collate_encoded_teams,
    compute_cultivation_pair_metrics,
    compute_surrogate_metrics,
)
from backend.sim.factory import SimFactory  # noqa: E402


def _load_jsonl_multi(paths_spec: str) -> list[dict[str, Any]]:
    """支持单个路径或逗号分隔的多个 `.jsonl` 路径合并加载（跳过不存在的可选文件前需保证至少一个有效）。"""
    rows: list[dict[str, Any]] = []
    for raw in [p.strip() for p in paths_spec.split(",") if p.strip()]:
        p = Path(raw)
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8") as f:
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
        if "team_a" not in r or "team_b" not in r:
            continue
        out.append({
            "enc_a": encode_team(r["team_a"], vocab, factory),
            "enc_b": encode_team(r["team_b"], vocab, factory),
            "target": float(r["win_rate_a"]),
            "weight": float(r.get("num_games", 8)),
        })
    return out


def _preencode_cultivation_pairs(
    rows: list[dict[str, Any]],
    vocab: TeamBuildVocab,
    factory: SimFactory,
) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        if "team_base" not in r or "team_mut" not in r or "team_opp" not in r:
            continue
        out.append({
            "enc_base": encode_team(r["team_base"], vocab, factory),
            "enc_mut": encode_team(r["team_mut"], vocab, factory),
            "enc_opp": encode_team(r["team_opp"], vocab, factory),
            "wr_base": float(r["wr_base"]),
            "wr_mut": float(r["wr_mut"]),
            "delta_wr": float(r["delta_wr"]),
            "weight": float(r.get("num_games", 16)),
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


def _eval_cultivation_loader(
    model: TeamMatchupSurrogate,
    pairs: list[dict[str, Any]],
    batch_size: int,
    device: str,
) -> dict[str, float]:
    if not pairs:
        return {}
    model.eval()
    pred_deltas: list[np.ndarray] = []
    true_deltas: list[np.ndarray] = []
    with torch.no_grad():
        for i in range(0, len(pairs), batch_size):
            batch = pairs[i : i + batch_size]
            t_base = collate_encoded_teams([x["enc_base"] for x in batch], device)
            t_mut = collate_encoded_teams([x["enc_mut"] for x in batch], device)
            t_opp = collate_encoded_teams([x["enc_opp"] for x in batch], device)
            p_base = model(t_base, t_opp).cpu().numpy()
            p_mut = model(t_mut, t_opp).cpu().numpy()
            pred_deltas.append(p_mut - p_base)
            true_deltas.append(np.array([x["delta_wr"] for x in batch], dtype=np.float64))
    return compute_cultivation_pair_metrics(
        np.concatenate(pred_deltas),
        np.concatenate(true_deltas),
    )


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
        meta_teams_path=args.meta_teams or None,
    )
    print("采样完成:", json.dumps(stats, ensure_ascii=False))
    return 0


def cmd_sample_cultivation(args: argparse.Namespace) -> int:
    stats = sample_cultivation_pairs_dataset(
        args.out,
        model_path=args.model,
        num_pairs=args.pairs,
        games_per_side=args.games,
        split=args.split,
        device=args.device,
        seed=args.seed,
        max_turns=args.max_turns,
        log_every=args.log_every,
        num_envs=args.num_envs,
        meta_teams_path=args.meta_teams or None,
    )
    print("精细培养配对采样完成:", json.dumps(stats, ensure_ascii=False))
    return 0


def cmd_train(args: argparse.Namespace) -> int:
    device = args.device
    if device == "cuda" and not torch.cuda.is_available():
        device = "cpu"

    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)

    factory = SimFactory()
    if args.init_from and Path(args.init_from).exists():
        model, vocab, _ = TeamMatchupSurrogate.load(args.init_from, device=device)
        # 按本次训练命令行覆盖正则超参
        model.team_encoder.id_dropout = float(args.id_dropout)
        model.cfg.id_dropout = float(args.id_dropout)
        print(f"热启动权重已加载 ← {args.init_from}")
    else:
        vocab = TeamBuildVocab.build_default(factory)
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

    raw_train = _load_jsonl_multi(args.train_data)
    if not raw_train:
        raise ValueError(f"Empty training file(s): {args.train_data}")

    if args.val_data:
        raw_val = _load_jsonl_multi(args.val_data)
    else:
        shuffled = list(raw_train)
        rng.shuffle(shuffled)
        cut = max(1, int(len(shuffled) * 0.85))
        raw_train, raw_val = shuffled[:cut], shuffled[cut:]

    train_enc = _preencode_rows(raw_train, vocab, factory)
    val_enc = _preencode_rows(raw_val, vocab, factory)

    cult_train = (
        _preencode_cultivation_pairs(_load_jsonl_multi(args.cultivation_train), vocab, factory)
        if args.cultivation_train
        else []
    )
    cult_val = (
        _preencode_cultivation_pairs(_load_jsonl_multi(args.cultivation_val), vocab, factory)
        if args.cultivation_val
        else []
    )
    print(
        f"加载完成: train={len(train_enc)}, val={len(val_enc)}, "
        f"cult_train={len(cult_train)}, cult_val={len(cult_val)}, device={device}"
    )

    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, args.epochs))

    best_select_score = float("inf")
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

        # 精细培养成对排序更新（CRN Pairwise Delta Loss + 辅助 BCE）
        # 临时关闭 id_dropout，避免 base 与 mut 两次独立随机丢 ID 制造远超 2%–5% 培养差的虚假噪声
        pair_loss_sum = 0.0
        pair_n = 0
        if cult_train and args.pair_loss_weight > 0.0:
            saved_id_dropout = model.team_encoder.id_dropout
            model.team_encoder.id_dropout = 0.0
            try:
                p_order = list(range(len(cult_train)))
                rng.shuffle(p_order)
                p_bs = max(8, args.batch_size // 2)
                for i in range(0, len(p_order), p_bs):
                    p_batch = [cult_train[k] for k in p_order[i : i + p_bs]]
                    t_base = collate_encoded_teams([x["enc_base"] for x in p_batch], device)
                    t_mut = collate_encoded_teams([x["enc_mut"] for x in p_batch], device)
                    t_opp = collate_encoded_teams([x["enc_opp"] for x in p_batch], device)
                    y_base = torch.tensor([x["wr_base"] for x in p_batch], dtype=torch.float32, device=device)
                    y_mut = torch.tensor([x["wr_mut"] for x in p_batch], dtype=torch.float32, device=device)
                    d_true = torch.tensor([x["delta_wr"] for x in p_batch], dtype=torch.float32, device=device)

                    lg_base = model.forward_logits(t_base, t_opp)
                    lg_mut = model.forward_logits(t_mut, t_opp)
                    p_base = torch.sigmoid(lg_base)
                    p_mut = torch.sigmoid(lg_mut)
                    d_pred = p_mut - p_base

                    delta_loss = F.huber_loss(d_pred, d_true, delta=0.10)
                    aux_bce = 0.5 * (
                        F.binary_cross_entropy_with_logits(lg_base, y_base)
                        + F.binary_cross_entropy_with_logits(lg_mut, y_mut)
                    )
                    total_p_loss = float(args.pair_loss_weight) * delta_loss + 0.35 * aux_bce

                    opt.zero_grad()
                    total_p_loss.backward()
                    torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                    opt.step()

                    pair_loss_sum += float(delta_loss.item()) * len(p_batch)
                    pair_n += len(p_batch)
            finally:
                model.team_encoder.id_dropout = saved_id_dropout

        scheduler.step()
        tr_loss = tr_loss_sum / max(1, tr_n)
        val_loss, val_m = _eval_loader(model, val_enc, args.batch_size, device)
        cult_m = _eval_cultivation_loader(model, cult_val, args.batch_size, device)

        select_score = val_loss + (0.5 * float(cult_m["delta_mae"]) if cult_m else 0.0)
        marker = ""
        if select_score < best_select_score:
            best_select_score = select_score
            best_metrics = {
                "epoch": epoch,
                "val_loss": round(val_loss, 4),
                "select_score": round(select_score, 4),
                **val_m,
                **({"cultivation_val": cult_m} if cult_m else {}),
            }
            model.save(out_path, vocab, extra={"best_metrics": best_metrics})
            marker = " *best*"

        if epoch == 1 or epoch % 5 == 0 or epoch == args.epochs or marker:
            cult_str = (
                f" | cult_acc={cult_m['pair_dir_acc']:.3f} cult_mae={cult_m['delta_mae']:.4f}"
                if cult_m
                else ""
            )
            pair_str = f" pair_huber={pair_loss_sum / max(1, pair_n):.4f}" if pair_n > 0 else ""
            print(
                f"epoch {epoch:3d}/{args.epochs} | tr_bce={tr_loss:.4f}{pair_str} | "
                f"val_bce={val_loss:.4f} mae={val_m['mae']:.4f} "
                f"spearman={val_m['spearman']:.4f} dir_acc={val_m['dir_acc']:.3f}{cult_str}{marker}",
                flush=True,
            )

    print("训练完成，最优验证指标:", json.dumps(best_metrics, ensure_ascii=False))
    print(f"权重已保存 → {out_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="局外胜率代理模型采样与训练工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_s = sub.add_parser("sample", help="用 Rust 引擎批量采样宏观对战胜率")
    p_s.add_argument("--model", required=True, help="冻结局内 SpireBattleNet 权重路径")
    p_s.add_argument("--out", required=True, help="输出 .jsonl 路径")
    p_s.add_argument("--matchups", type=int, default=200)
    p_s.add_argument("--games", type=int, default=8)
    p_s.add_argument("--num-envs", type=int, default=64, help="并发 Rust 环境数（A/B 双方合批 GPU 推理）")
    p_s.add_argument("--split", choices=["train", "holdout"], default="train")
    p_s.add_argument("--meta-teams", default="", help="可选：自定义 meta_teams.json 路径（如协同进化池）")
    p_s.add_argument("--device", default="cuda")
    p_s.add_argument("--seed", type=int, default=42)
    p_s.add_argument("--max-turns", type=int, default=80)
    p_s.add_argument("--all-tiers", action="store_true", help="包含 tier2 精灵")
    p_s.add_argument("--log-every", type=int, default=10)

    p_c = sub.add_parser("sample-cultivation", help="用 CRN 共用种子采样锁宠精细培养配对数据")
    p_c.add_argument("--model", required=True, help="冻结局内 SpireBattleNet 权重路径")
    p_c.add_argument("--out", required=True, help="输出精细培养配对 .jsonl 路径")
    p_c.add_argument("--pairs", type=int, default=150, help="控制变量配对数量")
    p_c.add_argument("--games", type=int, default=16, help="每侧对局数（同组共用随机种子）")
    p_c.add_argument("--num-envs", type=int, default=64)
    p_c.add_argument("--split", choices=["train", "holdout"], default="train")
    p_c.add_argument("--meta-teams", default="", help="可选：自定义 meta_teams.json 路径")
    p_c.add_argument("--device", default="cuda")
    p_c.add_argument("--seed", type=int, default=42)
    p_c.add_argument("--max-turns", type=int, default=80)
    p_c.add_argument("--log-every", type=int, default=20)

    p_t = sub.add_parser("train", help="训练胜率代理模型 V(TeamA, TeamB)")
    p_t.add_argument("--train-data", required=True, help="宏观对局 .jsonl（支持逗号分隔多文件）")
    p_t.add_argument("--val-data", default="", help="盲测对局 .jsonl")
    p_t.add_argument("--cultivation-train", default="", help="可选：CRN 精细培养配对训练集 .jsonl")
    p_t.add_argument("--cultivation-val", default="", help="可选：CRN 精细培养配对盲测集 .jsonl")
    p_t.add_argument("--pair-loss-weight", type=float, default=1.5, help="精细培养成对排序 Huber 损失权重")
    p_t.add_argument("--init-from", default="", help="可选：热启动已有代理模型 .pt 路径")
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
    if args.cmd == "sample":
        return cmd_sample(args)
    if args.cmd == "sample-cultivation":
        return cmd_sample_cultivation(args)
    return cmd_train(args)


if __name__ == "__main__":
    raise SystemExit(main())
