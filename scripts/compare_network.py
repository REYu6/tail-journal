"""Compare large-transfer campaigns and replay the gzip rule on recorded decisions."""
import argparse
import json
from pathlib import Path
from statistics import median

from scripts.summarize_network import VARIANTS, validate
from server.transfer import LinkProfile, MIB

LINKS = {"down_limited": "下行受限", "asymmetric": "上下行不对称", "fast": "高速对称"}
JOINT = VARIANTS[3]


def aligned(before, after):
    old, new = validate(before), validate(after)
    for field in ("seed", "interval_s", "shapes"):
        if before[field] != after[field]:
            raise ValueError(f"实验参数不一致 {field}")
    if old.keys() != new.keys():
        raise ValueError("轮次不一致")
    for key in old:
        for field in ("order", "limits_mib_s", "raw_bytes", "download_bytes"):
            if old[key][JOINT][field] != new[key][JOINT][field]:
                raise ValueError(f"两次实验输入不一致 {key} {field}")
    return old, new


def groups(data, link, variant=JOINT):
    return [g[variant] for (scenario, _), g in sorted(data.items()) if scenario == link]


def tasks(rows):
    return [t for r in rows for t in r["traces"]]


def gain(before, after):
    return median(1 - b["batch_s"] / a["batch_s"] for a, b in zip(before, after, strict=True))


def replay(rows, shapes, improved):
    """Hold each decision's inputs fixed. This is not a simulated batch duration."""
    old, guarded = 0, 0
    for r in rows:
        for t, kind, encoding in zip(r["traces"], r["order"], r["encodings"], strict=True):
            _, nx, ny = shapes[kind]
            size = 84 + 100 * nx * ny
            d = t["decision"]
            link = LinkProfile(ratio=d["ratio"], codec_per_mib=d["codec_per_mib"])
            original = d["gzip_s"] < d["raw_s"]
            safe = link.upload(size, d["up_mib_s"], "auto")[1]
            if (safe if improved else original) != (encoding == "gzip"):
                raise ValueError(f"决策与编码不符 {r['round']} {t['job']}")
            old += original
            guarded += safe
    return old, guarded


def compare(before, after, diagnostic):
    old, new = aligned(before, after)
    print("| 配置 | 原版压缩单数 | 新版压缩单数 | 原版批次秒数 | 新版批次秒数 |"
          " 新版相对原版 | 新版相对基线 | 新版相对固定 gzip |")
    print("|---|---:|---:|---|---|---:|---:|---:|")
    for key, name in LINKS.items():
        a, b = groups(old, key), groups(new, key)
        values = [name]
        values += [f"{sum(x['gzip_jobs'] for x in rows)}/{len(tasks(rows))}" for rows in (a, b)]
        values += [" / ".join(f"{r['batch_s']:.3f}" for r in rows) for rows in (a, b)]
        values += [f"{gain(ref, b):+.1%}" for ref in (a, groups(new, key, VARIANTS[0]),
                                                      groups(new, key, VARIANTS[4]))]
        print("| " + " | ".join(values) + " |")
    print("\n| 高速组上传方式 | 18.75 MiB 回传秒数 | 37.50 MiB 回传秒数 | 每批平均回传 MiB |")
    print("|---|---:|---:|---:|")
    for label, runs in (("原版联合", groups(old, "fast")),
                        ("新版多维原样", groups(new, "fast", VARIANTS[1])),
                        ("新版联合", groups(new, "fast")),
                        ("新版多维固定 gzip", groups(new, "fast", VARIANTS[4]))):
        times = [median(t["return_s"] for t in tasks(runs) if t["job"].endswith(s))
                 for s in ("down", "up")]
        wire = sum(r["upload_bytes"] for r in runs) / MIB / len(runs)
        print(f"| {label} | {times[0]:.3f} | {times[1]:.3f} | {wire:.2f} |")
    diag = diagnostic["ablation"]
    fast = groups(new, "fast")
    if not diag or len(diag) != len(fast) or diagnostic["shapes"] != after["shapes"]:
        raise ValueError("诊断数据缺少轮次或输入不一致")
    for r, match in zip(diag, fast, strict=True):
        if any(r[k] != match[k] for k in ("round", "order", "scenario", "limits_mib_s",
                                          "policy", "compression", "verified", "jobs")):
            raise ValueError("诊断数据与主实验不匹配")
    print("\n| 高速组决策记录 | 上传前估计中位数 MiB/s | PUT 有效吞吐中位数 MiB/s | 绝对相对误差中位数 | 原规则压缩单数 | 加入余量后压缩单数 |")
    print("|---|---:|---:|---:|---:|---:|")
    for label, rows, improved in (("原版补测", diag, False), ("新版实测", fast, True)):
        predicted = median(t["decision"]["up_mib_s"] for t in tasks(rows))
        actual = [t["upload_bytes"] / MIB / t["upload"]["elapsed_s"] for t in tasks(rows)]
        error = median(abs(t["decision"]["up_mib_s"] / rate - 1)
                       for t, rate in zip(tasks(rows), actual, strict=True))
        count = len(actual)
        a, b = replay(rows, after["shapes"], improved)
        print(f"| {label} | {predicted:.2f} | {median(actual):.2f} | {error:.1%} | "
              f"{a}/{count} | {b}/{count} |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("before", "after", "diagnostic"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    compare(*(json.loads(p.read_bytes()) for p in (args.before, args.after, args.diagnostic)))
