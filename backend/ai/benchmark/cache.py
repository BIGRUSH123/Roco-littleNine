"""backend/ai/benchmark/cache.py — 边级/配对级 SQLite 结果缓存与断点续跑存储。

核心特性：
  1. **防串味键空间**：按 `(rules_key, fp_lo, fp_hi, pair_key)` 联合索引，其中：
     - `rules_key` 绑定 `benchmark_version / max_turns / adjudicate_cap / draw_margin / engine_sha256`
     - `fp_lo / fp_hi` 绑定双方 `AgentSpec` 的 `(kind, params, ref_sha256)`（不依赖别名，权重改动即自动失效）
     - `pair_key` 绑定 `(suite, lineup_hash, battle_seed, roster_seed)`（跨套件子集仍可命中并自动映射 `pair_id`）
  2. **无序对称复用**：`A vs B` 与 `B vs A` 共享同一缓存槽位，读取时自动按当前方向还原视角。
  3. **逐对原子落盘**：WAL 模式逐对提交，中途 `Ctrl-C` 或进程中断后重跑自动断点续跑；超时局不写入缓存以便重试。
  4. **败局轨迹按需升级**：开启 `--dump-losses` 时，若旧缓存未采集轨迹且该对存在败局，自动回源补跑并更新缓存。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from backend.ai.benchmark.specs import AgentSpec, _cached_file_sha256
from backend.ai.benchmark.suites import MatchupPair


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def agent_spec_fingerprint(spec: AgentSpec) -> str:
    """计算 AgentSpec 的内容指纹（不含显示别名，权重文件变化即自动失效）。"""
    ref_sha = ""
    if spec.ref:
        p = Path(spec.ref)
        if p.exists() and p.is_file():
            ref_sha = _cached_file_sha256(p)
        else:
            ref_sha = str(spec.ref)
    return _sha256_json(
        {
            "kind": spec.kind,
            "params": dict(spec.params),
            "ref_sha256": ref_sha,
        }
    )


def rules_fingerprint(
    *,
    benchmark_version: str,
    max_turns: int,
    adjudicate_cap: bool,
    draw_margin: float,
    engine_sha256: str,
) -> str:
    """计算对局规则与引擎版本指纹，防止跨口径/跨引擎混用缓存。"""
    return _sha256_json(
        {
            "benchmark_version": str(benchmark_version),
            "max_turns": int(max_turns),
            "adjudicate_cap": bool(adjudicate_cap),
            "draw_margin": float(draw_margin) if adjudicate_cap else 0.0,
            "engine_sha256": str(engine_sha256),
        }
    )


def pair_fingerprint(pair: MatchupPair) -> str:
    """计算阵容对指纹（与全局 pair_id 解耦，子集复用也可命中）。"""
    return _sha256_json(
        {
            "suite": pair.suite,
            "lineup_hash": pair.lineup_hash,
            "battle_seed": int(pair.battle_seed),
            "roster_seed": int(pair.roster_seed),
        }
    )


def _resolve_db_path(path: str | Path) -> Path:
    p = Path(path)
    if p.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
        return p
    return p / "bench_cache.sqlite3"


def _remap_rows(rows: list[dict[str, Any]], pair_id: int) -> list[dict[str, Any]]:
    return [{**r, "pair_id": int(pair_id)} for r in rows]


def _remap_losses(
    losses: list[dict[str, Any]],
    *,
    cand_name: str,
    opp_name: str,
    pair_id: int,
) -> list[dict[str, Any]]:
    return [
        {
            **rec,
            "candidate": cand_name,
            "opponent": opp_name,
            "pair_id": int(pair_id),
        }
        for rec in losses
    ]


class BenchmarkCache:
    """基于 SQLite WAL 模式的配对级结果缓存（主进程单写，安全支持断点续跑）。"""

    def __init__(self, path: str | Path):
        self.db_path = _resolve_db_path(path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pair_results (
                rules_key TEXT NOT NULL,
                fp_lo TEXT NOT NULL,
                fp_hi TEXT NOT NULL,
                pair_key TEXT NOT NULL,
                has_loss_traces INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (rules_key, fp_lo, fp_hi, pair_key)
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> BenchmarkCache:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def get_pair(
        self,
        *,
        rules_key: str,
        fp_p1: str,
        fp_p2: str,
        pair: MatchupPair,
        p1_name: str,
        p2_name: str,
        require_loss_traces: bool = False,
    ) -> dict[str, Any] | None:
        swapped = fp_p1 > fp_p2
        fp_lo, fp_hi = (fp_p2, fp_p1) if swapped else (fp_p1, fp_p2)
        p_key = pair_fingerprint(pair)
        row = self._conn.execute(
            """
            SELECT has_loss_traces, payload_json
            FROM pair_results
            WHERE rules_key = ? AND fp_lo = ? AND fp_hi = ? AND pair_key = ?
            """,
            (rules_key, fp_lo, fp_hi, p_key),
        ).fetchone()
        if row is None:
            return None

        has_traces = bool(row[0])
        payload = json.loads(row[1])

        if require_loss_traces and not has_traces:
            has_any_loss = any(
                r.get("score") == 0.0
                for r in (*payload.get("rows_lo", []), *payload.get("rows_hi", []))
            )
            if has_any_loss:
                return None

        rows_lo = payload["rows_lo"]
        rows_hi = payload["rows_hi"]
        diag_lo = payload["diag_lo"]
        diag_hi = payload["diag_hi"]
        losses_lo = payload.get("losses_lo", [])
        losses_hi = payload.get("losses_hi", [])
        engine_side_pair = payload.get("engine_side_pair", [])

        if swapped:
            rows_p1, rows_p2 = rows_hi, rows_lo
            diag_p1, diag_p2 = diag_hi, diag_lo
            losses_p1, losses_p2 = losses_hi, losses_lo
        else:
            rows_p1, rows_p2 = rows_lo, rows_hi
            diag_p1, diag_p2 = diag_lo, diag_hi
            losses_p1, losses_p2 = losses_lo, losses_hi

        return {
            "p1_name": p1_name,
            "p2_name": p2_name,
            "pair_id": pair.pair_id,
            "rows_p1": _remap_rows(rows_p1, pair.pair_id),
            "rows_p2": _remap_rows(rows_p2, pair.pair_id),
            "diag_p1": [dict(d) for d in diag_p1],
            "diag_p2": [dict(d) for d in diag_p2],
            "losses_p1": _remap_losses(
                losses_p1, cand_name=p1_name, opp_name=p2_name, pair_id=pair.pair_id
            ),
            "losses_p2": _remap_losses(
                losses_p2, cand_name=p2_name, opp_name=p1_name, pair_id=pair.pair_id
            ),
            "engine_side_pair": _remap_rows(engine_side_pair, pair.pair_id),
        }

    def put_pair(
        self,
        *,
        rules_key: str,
        fp_p1: str,
        fp_p2: str,
        pair: MatchupPair,
        result: dict[str, Any],
        has_loss_traces: bool,
    ) -> bool:
        """写入单个无超时完整配对到缓存；若包含超时局则跳过写入并返回 False。"""
        rows_p1 = result.get("rows_p1", [])
        rows_p2 = result.get("rows_p2", [])
        if any(r.get("timed_out") or r.get("score") is None for r in (*rows_p1, *rows_p2)):
            return False

        swapped = fp_p1 > fp_p2
        fp_lo, fp_hi = (fp_p2, fp_p1) if swapped else (fp_p1, fp_p2)
        if swapped:
            payload = {
                "rows_lo": rows_p2,
                "rows_hi": rows_p1,
                "diag_lo": result.get("diag_p2", []),
                "diag_hi": result.get("diag_p1", []),
                "losses_lo": result.get("losses_p2", []),
                "losses_hi": result.get("losses_p1", []),
                "engine_side_pair": result.get("engine_side_pair", []),
            }
        else:
            payload = {
                "rows_lo": rows_p1,
                "rows_hi": rows_p2,
                "diag_lo": result.get("diag_p1", []),
                "diag_hi": result.get("diag_p2", []),
                "losses_lo": result.get("losses_p1", []),
                "losses_hi": result.get("losses_p2", []),
                "engine_side_pair": result.get("engine_side_pair", []),
            }

        p_key = pair_fingerprint(pair)
        self._conn.execute(
            """
            INSERT OR REPLACE INTO pair_results (
                rules_key, fp_lo, fp_hi, pair_key, has_loss_traces, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rules_key,
                fp_lo,
                fp_hi,
                p_key,
                1 if has_loss_traces else 0,
                json.dumps(payload, ensure_ascii=False, allow_nan=False),
                time.time(),
            ),
        )
        self._conn.commit()
        return True

    def count_entries(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM pair_results").fetchone()
        return int(row[0]) if row else 0


__all__ = [
    "BenchmarkCache",
    "agent_spec_fingerprint",
    "pair_fingerprint",
    "rules_fingerprint",
]
