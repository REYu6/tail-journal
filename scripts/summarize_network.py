"""Validate and summarize matched network_lab runs as Markdown tables."""

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

VARIANTS = (
    ("adaptive", "off"),
    ("multidim", "off"),
    ("adaptive", "auto"),
    ("multidim", "auto"),
    ("multidim", "gzip"),
)


def summarize_transfers(rows):
    """Compare the same payload for one direction at a time, across all policies."""
    by_link = defaultdict(list)
    for row in rows:
        for trace, encoding in zip(row["traces"], row["encodings"], strict=True):
            key = (row["scenario"], trace["node"], trace["download_bytes"] // 2**20)
            by_link[key].append((trace, encoding))

    def timing(samples, field):
        return f"{median(t[field] for t in samples):.3f} ({len(samples)})" if samples else "—"

    print("\n| 场景 | 节点 | 下载 MiB | 下载秒数 (单数) | 处理秒数 (单数) | 原样回传秒数 (单数) | gzip 回传秒数 (单数) |")
    print("|---|---|---:|---:|---:|---:|---:|")
    for (scenario, node, mib), records in sorted(by_link.items()):
        traces = [t for t, _ in records]
        values = [timing(traces, "get_s"), timing(traces, "compute_s")]
        for mode in ("identity", "gzip"):
            values.append(timing([t for t, e in records if e == mode], "return_s"))
        print(f"| {scenario} | {node} | {mib} | " + " | ".join(values) + " |")


def validate_timing(trace, key):
    for field in ("probe", "upload"):
        timing = trace[field]
        if not all(math.isfinite(timing[k]) and timing[k] > 0
                   for k in ("elapsed_s", "send_s", "receive_s", "after")):
            raise ValueError(f"收发计时缺失 {key}")
    if trace["upload"]["size"] != trace["upload_bytes"]:
        raise ValueError(f"收发字节数不一致 {key}")
    decision = trace["decision"]
    if not all(math.isfinite(decision[k]) and decision[k] > 0
               for k in ("up_mib_s", "raw_s", "gzip_s", "ratio")):
        raise ValueError(f"压缩决策参数异常 {key}")


def validate(data):
    single = "single" in data
    large = "shapes" in data
    variants = VARIANTS[:2] if single else VARIANTS
    rows = data["single" if single else "ablation"]
    groups = defaultdict(dict)
    paired = {}
    for r in rows:
        key = r["scenario"], r["round"]
        inputs = r["order"], r["limits_mib_s"], r["raw_bytes"]
        if paired.setdefault(key, inputs) != inputs:
            raise ValueError(f"同轮输入或链路不一致 {key}")
        n = r["jobs"]
        if not (r["verified"] == n == len(r["order"]) == len(r["encodings"])
                == len(r["assignments"]) == len(r["latencies_s"])):
            raise ValueError(f"缺少任务或未逐单校验 {key}")
        if large:
            traces = r["traces"]
            if len(traces) != n or sum(t["upload_bytes"] for t in traces) != r["upload_bytes"]:
                raise ValueError(f"传输记录不完整 {key}")
            raw_total = 0
            pairs = zip(r["order"], r["assignments"], r["encodings"], traces, strict=True)
            for index, (kind, node, enc, timing) in enumerate(pairs, start=1):
                if data.get("measurement") == "body-timing-v2":
                    validate_timing(timing, key)
                mib, nx, ny = data["shapes"][kind]
                expected = mib * 2**20
                raw = 84 + 100 * nx * ny
                raw_total += raw
                if timing["job"] != f"lab-{index:03d}-{kind}" or not all(
                        math.isfinite(timing[k]) and timing[k] > 0
                        for k in ("get_s", "compute_s", "return_s")):
                    raise ValueError(f"任务或计时不一致 {key}")
                if (enc not in ("identity", "gzip") or timing["upload_bytes"] <= 0
                        or (enc == "identity" and timing["upload_bytes"] != raw)
                        or (r["compression"] == "off" and enc != "identity")
                        or (r["compression"] == "gzip" and enc != "gzip")):
                    raise ValueError(f"编码或上传字节数错误 {key}")
                if timing["node"] != node or timing["download_bytes"] != expected:
                    raise ValueError(f"节点或下载量不一致 {key}")
            if raw_total != r["raw_bytes"]:
                raise ValueError(f"原始输出大小不一致 {key}")
            if sum(t["download_bytes"] for t in traces) != r["download_bytes"]:
                raise ValueError(f"下载总量不一致 {key}")
        variant = r["policy"], r["compression"]
        if variant in groups[key] or r["gzip_jobs"] != r["encodings"].count("gzip"):
            raise ValueError(f"重复记录或编码数量不符 {key}")
        groups[key][variant] = r
    scenarios = {"single"} if single else {"original", "asymmetric", "fast"}
    if large:
        scenarios = {"down_limited", "asymmetric", "fast"}
    rounds = max((r["round"] for r in rows), default=0)
    expected = {(s, i) for s in scenarios for i in range(1, rounds + 1)}
    if not rows or set(groups) != expected or any(set(g) != set(variants) for g in groups.values()):
        raise ValueError("实验组不完整")
    return groups


def summarize(data):
    groups = validate(data)
    single = "single" in data
    large = "shapes" in data
    variants = VARIANTS[:2] if single else VARIANTS
    rows = data["single" if single else "ablation"]
    print("| 场景 | 调度 | 压缩 | 各轮完工时间 (s) | 中位数 (s) | 每批平均上传 (MiB) | gzip 单数 |")
    print("|---|---|---|---|---:|---:|---:|")
    for scenario in dict.fromkeys(r["scenario"] for r in rows):
        matched = [g for (s, _), g in sorted(groups.items()) if s == scenario]
        for variant in variants:
            samples = [g[variant] for g in matched]
            times = [r["batch_s"] for r in samples]
            upload = sum(r["upload_bytes"] for r in samples) / len(samples) / 2**20
            count = sum(r["gzip_jobs"] for r in samples)
            jobs = sum(r["jobs"] for r in samples)
            print(f"| {scenario} | {variant[0]} | {variant[1]} | "
                  f"{' / '.join(f'{t:.3f}' for t in times)} | {median(times):.3f} | "
                  f"{upload:.3f} | {count}/{jobs} |")
    if single:
        return
    print("\n| 场景 | 只改调度 | 只开压缩 | 同时开启 | 已压缩时再改调度 | 多维下自适应替代固定压缩 |")
    print("|---|---:|---:|---:|---:|---:|")
    for scenario in dict.fromkeys(r["scenario"] for r in rows):
        pairs = [g for (s, _), g in groups.items() if s == scenario]
        effects = []
        for base, change in ((0, 1), (0, 2), (0, 3), (2, 3), (4, 3)):
            gain = median(1 - g[variants[change]]["batch_s"] / g[variants[base]]["batch_s"]
                          for g in pairs)
            effects.append(f"{gain:+.1%}")
        print(f"| {scenario} | " + " | ".join(effects) + " |")

    if large:
        summarize_transfers(rows)


def plot(rows, output):
    """Optional offline figure for the course report. No server dependency."""
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.sans-serif": ["WenQuanYi Micro Hei", "Microsoft YaHei",
                                           "PingFang SC", "Noto Sans CJK SC", "DejaVu Sans"],
                         "font.size": 12, "text.color": "#183047",
                         "xtick.color": "#53677b", "ytick.color": "#183047"})
    fig, axes = plt.subplots(1, 3, figsize=(14, 5.8), sharey=True)
    fig.subplots_adjust(left=.17, right=.97, top=.74, bottom=.20, wspace=.16)
    labels = ["原调度 · 原样", "多维调度 · 原样", "原调度 · 自适应压缩",
              "多维调度 · 自适应压缩", "多维调度 · 固定 gzip"]
    colors = ["#8093a5", "#4479aa", "#239289", "#00695f", "#bd752f"]
    scenarios = [("original", "原带宽配置"), ("asymmetric", "上下行不对称"), ("fast", "高速对称")]
    if any(r["scenario"] == "down_limited" for r in rows):
        scenarios[0] = ("down_limited", "下行受限")
        colors = ["#cba6bd", "#8e6d88", "#aa5984", "#712355", "#523849"]
    upper = max(r["batch_s"] for r in rows) * 1.19
    for axis, (scenario, title) in zip(axes, scenarios):
        axis.set_title(title, fontsize=15, pad=12)
        axis.set_xlim(0, upper)
        axis.set_ylim(4.6, -.6)
        axis.set_yticks(range(len(labels)), labels)
        axis.tick_params(length=0, pad=8)
        axis.spines[:].set_visible(False)
        axis.grid(axis="x", color="#dde5ec")
        axis.set_axisbelow(True)
        for i, variant in enumerate(VARIANTS):
            times = [r["batch_s"] for r in rows if r["scenario"] == scenario
                     and (r["policy"], r["compression"]) == variant]
            center = median(times)
            axis.barh(i, center, color=colors[i], height=.48)
            axis.scatter(times, [i] * len(times), s=32, facecolor="white",
                         edgecolor="#283e51", zorder=3)
            axis.text(max(times) + upper * .03, i, f"{center:.2f}", va="center")
    fig.text(.03, .90, "双节点批次完工时间（秒）", fontsize=21, weight="bold")
    fig.text(.03, .055, f"条形和数字为各轮中位数，空心点为每轮实测值。每批 {rows[0]['jobs']} 单，回环 HTTP，应用层限速。", color="#53677b")
    fig.savefig(output, dpi=165)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--plot", type=Path, help="optional ablation chart (requires Matplotlib)")
    args = parser.parse_args()
    data = json.loads(args.results.read_text())
    summarize(data)
    if args.plot:
        if "ablation" not in data:
            parser.error("--plot requires ablation results")
        plot(data["ablation"], args.plot)
