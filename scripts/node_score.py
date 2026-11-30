#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""节点质量评分：让「高质量节点优先使用、劣质节点自动淘汰」有据可依。

为什么需要它
------------
原来的 ``pick`` 只做一次性探测（每个节点探 2 次，过 1 次就算干净），然后
按**当次探测耗时**排序。这有三个问题：

1. **没有记忆**：每轮扫描都从零开始，节点上一轮表现如何完全不影响本轮判断，
   于是「长期稳定」和「刚好蒙对一次」的节点被一视同仁。
2. **排序维度错了**：快 ≠ 不容易被 Cloudflare 拦。一个 0.5s 返回 403 的节点
   比一个 3s 返回 200 的节点糟糕得多，但按耗时排序它会排前面。
3. **不会淘汰**：节点进了池就一直在池里，直到下一轮扫描发现它挂了。中间这段
   时间它一直在拖低命中率。

评分模型
--------
每个节点维护一份档案，四个维度合成 0~100 分：

- **成功率（权重 0.65）**：EMA 指数滑动平均，近期结果权重更高，
  既跟踪劣化又不被单次抖动带偏。
- **延迟（权重 0.20）**：分档计分，快节点加分但权重有限——快不是目的。
- **连续稳定（权重 0.15）**：连续成功 streak 加分，连续失败直接扣分。
- **陈旧衰减**：超过 ``STALE_MINUTES`` 没验证过的节点，分数向中性值 50 收敛。
  廉价共享 IP 的存活时间以小时计，一周前的 100 分毫无意义。

用法
----
    from node_score import NodeScorer
    scorer = NodeScorer()
    scorer.record("节点A", ok=True, latency=1.8)   # 探测后记一笔
    scorer.rank(["节点A", "节点B"])                 # 按分数降序
    scorer.get("节点A")                            # 查看档案

命令行：
    python node_score.py show [--top 20]
    python node_score.py prune          # 清理订阅里已不存在的节点
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

__all__ = ["NodeScorer", "score_of", "DEFAULT_PATH"]

DEFAULT_PATH = Path(os.getenv("NODE_SCORE_PATH") or (Path(__file__).resolve().parent / "node_stats.json"))

# --- 评分权重（合计 1.0）------------------------------------------------- #
W_SUCCESS = 0.65
W_LATENCY = 0.20
W_STREAK = 0.15

# EMA 系数：0.3 意味着最近一次结果占 30% 权重。
# 再高会对单次抖动过敏感（一次偶发 403 就把好节点打下去），
# 再低则跟不上节点被封的速度（廉价 IP 劣化很快）。
EMA_ALPHA = 0.30

# 连续失败的直接扣分（在 100 分制上直接减）
FAIL_STREAK_PENALTY = 10

# 陈旧衰减：超过这个分钟数未验证，分数开始向 50 回归；
# 再过 STALE_FULL_MINUTES 分钟完全回归到 50（即「不确定」）。
STALE_MINUTES = 45
STALE_FULL_MINUTES = 180

# 样本量置信度：探测次数少于此值时分数向中性 50 收敛。
# 没有这一项的话，只探过 1 次且刚好通过的新节点能拿 87 分，反而会挤掉
# 久经考验的老节点 ——「蒙对一次」不该等价于「长期稳定」。
MIN_CONFIDENT_CHECKS = 3

# 低于此分不进 CLEAN 池
DEFAULT_MIN_SCORE = 50.0


def _latency_score(latency: float) -> float:
    """探测耗时 → 0~100。快是加分项但不是决定项。"""
    if latency <= 1.5:
        return 100.0
    if latency <= 3.0:
        return 80.0
    if latency <= 5.0:
        return 60.0
    if latency <= 8.0:
        return 35.0
    return 10.0


def score_of(entry: dict, now: float | None = None) -> float:
    """由节点档案计算综合评分（0~100）。"""
    now = time.time() if now is None else now
    checks = int(entry.get("checks") or 0)
    if checks == 0:
        return 0.0

    ema = float(entry.get("ema") or 0.0)
    latency = float(entry.get("latency_ema") or 8.0)
    streak = int(entry.get("streak") or 0)
    fail_streak = int(entry.get("fail_streak") or 0)

    success_part = ema * 100.0
    latency_part = _latency_score(latency)
    streak_part = min(streak, 6) / 6.0 * 100.0

    raw = W_SUCCESS * success_part + W_LATENCY * latency_part + W_STREAK * streak_part
    raw -= fail_streak * FAIL_STREAK_PENALTY

    # 陈旧衰减：信息越老越不可信，向中性 50 收敛
    last = float(entry.get("last_check") or 0.0)
    age_min = max(0.0, (now - last) / 60.0) if last else STALE_FULL_MINUTES
    if age_min > STALE_MINUTES:
        span = max(1.0, STALE_FULL_MINUTES - STALE_MINUTES)
        t = min(1.0, (age_min - STALE_MINUTES) / span)
        raw = raw * (1.0 - t) + 50.0 * t

    # 样本量置信度：探测次数不足时向中性收敛
    if checks < MIN_CONFIDENT_CHECKS:
        t = checks / MIN_CONFIDENT_CHECKS
        raw = raw * t + 50.0 * (1.0 - t)

    return max(0.0, min(100.0, raw))


class NodeScorer:
    """节点档案的读写与评分。数据在 ``node_stats.json`` 里持久化。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_PATH
        self.data = self._load()

    # -- 持久化 ---------------------------------------------------------- #
    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("nodes"), dict):
                return raw
        except (OSError, ValueError):
            pass
        return {"version": 1, "nodes": {}}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)  # 原子替换，避免写一半被 pick 读到
        except OSError as exc:
            print(f"⚠️  评分文件写入失败：{exc}")

    # -- 读写档案 -------------------------------------------------------- #
    def nodes(self) -> dict:
        return self.data.setdefault("nodes", {})

    def get(self, name: str) -> dict:
        return self.nodes().get(name) or {}

    def score(self, name: str) -> float:
        entry = self.get(name)
        return score_of(entry) if entry else 0.0

    def record(self, name: str, ok: bool, latency: float = 0.0) -> float:
        """记录一次探测结果，返回更新后的评分。"""
        nodes = self.nodes()
        e = nodes.setdefault(
            name,
            {"ema": 0.0, "latency_ema": 0.0, "streak": 0, "fail_streak": 0,
             "ok": 0, "total": 0, "checks": 0, "last_ok": 0.0, "last_check": 0.0},
        )
        prev_ema = float(e.get("ema") or 0.0)
        cur = 1.0 if ok else 0.0
        # 首次探测直接用本次结果，避免从 0 慢慢爬（新节点不给机会就永远进不来）
        e["ema"] = cur if not e.get("checks") else prev_ema * (1 - EMA_ALPHA) + cur * EMA_ALPHA

        prev_lat = float(e.get("latency_ema") or 0.0) or latency
        e["latency_ema"] = latency if not e.get("checks") else prev_lat * (1 - EMA_ALPHA) + latency * EMA_ALPHA

        e["total"] = int(e.get("total") or 0) + 1
        e["checks"] = int(e.get("checks") or 0) + 1
        e["ok"] = int(e.get("ok") or 0) + (1 if ok else 0)

        if ok:
            e["streak"] = int(e.get("streak") or 0) + 1
            e["fail_streak"] = 0
            e["last_ok"] = time.time()
        else:
            e["streak"] = 0
            e["fail_streak"] = int(e.get("fail_streak") or 0) + 1

        e["last_check"] = time.time()
        e["score"] = score_of(e)
        return float(e["score"])

    # -- 排序 / 筛选 ------------------------------------------------------ #
    def rank(self, names: list[str]) -> list[tuple[str, float]]:
        """按评分降序返回 [(节点名, 分数)]，无档案的节点排在最后（0 分）。"""
        return sorted(((n, self.score(n)) for n in names), key=lambda x: (-x[1], x[0]))

    def qualified(self, names: list[str], min_score: float = DEFAULT_MIN_SCORE) -> list[str]:
        """分数达标且降序排列的节点名（高分优先）。"""
        return [n for n, s in self.rank(names) if s >= min_score]

    def prune(self, alive: list[str]) -> int:
        """清理订阅里已不存在的节点档案，返回删除数量。"""
        keep = set(alive)
        nodes = self.nodes()
        dead = [n for n in nodes if n not in keep]
        for n in dead:
            nodes.pop(n, None)
        if dead:
            self.save()
        return len(dead)


def _cmd_show(scorer: NodeScorer, top: int) -> int:
    rows = scorer.rank(list(scorer.nodes().keys()))
    if not rows:
        print("还没有任何节点档案，先跑一次 pick")
        return 0
    print(f"{'分数':>6} {'成功率':>7} {'延迟':>7} {'连胜':>5} {'连败':>5} {'探测':>5}  节点")
    for name, s in rows[:top]:
        e = scorer.get(name)
        print(
            f"{s:6.1f} {float(e.get('ema') or 0)*100:6.0f}% "
            f"{float(e.get('latency_ema') or 0):6.1f}s "
            f"{int(e.get('streak') or 0):5d} {int(e.get('fail_streak') or 0):5d} "
            f"{int(e.get('checks') or 0):5d}  {name}"
        )
    return 0


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="节点质量评分")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_show = sub.add_parser("show", help="按分数列出节点")
    p_show.add_argument("--top", type=int, default=20)
    sub.add_parser("prune", help="清理已消失的节点档案")
    args = ap.parse_args()

    scorer = NodeScorer()
    if args.cmd == "show":
        return _cmd_show(scorer, args.top)
    if args.cmd == "prune":
        print(f"已清理 {scorer.prune([])} 个节点档案")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
