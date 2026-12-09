#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""换帧成片的独立回读校验。

校验项：
  1. 输出是合法 APNG，帧数、每帧 delay_num/delay_den、acTL num_plays 与原片一致；
  2. 被替换帧的整幅 RGBA 与替换 PNG 解码结果逐字节相同；
  3. 其余各帧“合成后的整幅 RGBA”与原动画对应帧完全相同；
  4. 输出文件字节数与 --expect-bytes（页面/API 报告值）一致；
  5. 若安装了 Pillow，再用它独立解码原片与成片，逐像素交叉核对。

用法：
  python3 tests/verify_output.py \
    --original samples/local_frame_depends_prev.apng \
    --replacement samples/replacement_160x120.png \
    --output /tmp/http_out.apng --frame 1 \
    [--expect-bytes 3974]
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from apng_codec import load_apng, load_static_png  # noqa: E402


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def pillow_frames(path: Path):
    """用 Pillow 读取 APNG 各帧（Pillow 的 APNG 插件返回合成后的全画布帧）。"""
    from PIL import Image  # type: ignore
    im = Image.open(path)
    frames = []
    durations = []
    loop = im.info.get("loop")
    n = getattr(im, "n_frames", 1)
    for i in range(n):
        im.seek(i)
        frames.append(im.convert("RGBA").tobytes())
        durations.append(im.info.get("duration"))
    return im.size, frames, durations, loop, n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--original", required=True)
    ap.add_argument("--replacement", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--frame", required=True, type=int, help="0 基被替换帧索引")
    ap.add_argument("--expect-bytes", type=int, default=None)
    ap.add_argument("--skip-pillow", action="store_true")
    args = ap.parse_args()

    failures = []
    notes = []

    orig_bytes = Path(args.original).read_bytes()
    repl_bytes = Path(args.replacement).read_bytes()
    out_bytes = Path(args.output).read_bytes()

    orig = load_apng(orig_bytes, "original")
    ow, oh, repl = load_static_png(repl_bytes, "replacement")
    out = load_apng(out_bytes, "output")

    # --- 元数据 ---
    if out.width != orig.width or out.height != orig.height:
        failures.append(f"画布变化：原 {orig.width}x{orig.height} -> "
                        f"成片 {out.width}x{out.height}")
    if len(out.frames) != len(orig.frames):
        failures.append(f"帧数变化：原 {len(orig.frames)} -> 成片 {len(out.frames)}")
    else:
        notes.append(f"帧数一致：{len(out.frames)}")
    if out.num_plays != orig.num_plays:
        failures.append(f"循环次数变化：原 num_plays={orig.num_plays} -> "
                        f"成片 {out.num_plays}")
    else:
        notes.append(f"循环次数一致：num_plays={out.num_plays}"
                     f"（0=无限）")
    od = [(f.delay_num, f.delay_den) for f in orig.frames]
    nd = [(f.delay_num, f.delay_den) for f in out.frames]
    if od != nd:
        failures.append(f"各帧时长变化：原 {od} -> 成片 {nd}")
    else:
        notes.append(f"各帧时长一致：{nd}")

    if (ow, oh) != (orig.width, orig.height):
        failures.append(f"替换图尺寸 {ow}x{oh} 与原画布 {orig.width}x{orig.height} 不一致")

    if not (0 <= args.frame < len(orig.states)):
        failures.append(f"帧号 {args.frame} 越界（共 {len(orig.states)} 帧）")
    else:
        k = args.frame
        # --- 目标帧 == 替换图 ---
        if out.states[k] != repl:
            diff = sum(1 for a, b in zip(out.states[k], repl) if a != b)
            failures.append(
                f"目标帧 {k} 与替换图像素不一致：{diff} 个字节不同；"
                f"out_sha={_sha(out.states[k])[:16]} repl_sha={_sha(repl)[:16]}")
        else:
            notes.append(f"目标帧 {k} 与替换 PNG 逐字节一致（{len(repl)} RGBA 字节，"
                         f"sha256={_sha(repl)[:16]}）")

        # --- 其余帧合成状态保持原样 ---
        for j in range(len(orig.states)):
            if j == k:
                continue
            if out.states[j] != orig.states[j]:
                diff = sum(1 for a, b in zip(out.states[j], orig.states[j]) if a != b)
                failures.append(
                    f"其余帧 {j} 合成像素被改变：{diff} 字节不同；"
                    f"orig_sha={_sha(orig.states[j])[:16]} "
                    f"out_sha={_sha(out.states[j])[:16]}")
        if not any(f.startswith("其余帧") for f in failures):
            kept = [j for j in range(len(orig.states)) if j != k]
            notes.append(f"其余帧 {kept} 的合成整幅 RGBA 与原片完全相同")

    # --- 字节数 ---
    if args.expect_bytes is not None and args.expect_bytes != len(out_bytes):
        failures.append(f"报告字节数 {args.expect_bytes} 与成片实际 "
                        f"{len(out_bytes)} 不符")
    else:
        notes.append(f"成片字节数：{len(out_bytes)}"
                     + (f"（与报告值 {args.expect_bytes} 一致）"
                        if args.expect_bytes is not None else ""))

    # --- Pillow 独立交叉验证 ---
    if not args.skip_pillow:
        try:
            o_size, o_frames, o_dur, o_loop, o_n = pillow_frames(Path(args.original))
            n_size, n_frames, n_dur, n_loop, n_n = pillow_frames(Path(args.output))
            notes.append(f"Pillow 独立解码：原片 {o_n} 帧 loop={o_loop} "
                         f"durations={[round(d, 1) if d else d for d in o_dur]}；"
                         f"成片 {n_n} 帧 loop={n_loop} "
                         f"durations={[round(d, 1) if d else d for d in n_dur]}")
            if o_n != n_n or o_loop != n_loop:
                failures.append(f"Pillow 元数据不一致：原 n={o_n}/loop={o_loop} "
                                f"成片 n={n_n}/loop={n_loop}")
            for i, (pf, our) in enumerate(zip(o_frames, orig.states)):
                if pf != our:
                    failures.append(f"Pillow 原片帧 {i} 与本工具合成结果不一致")
            for i, (pf, our) in enumerate(zip(n_frames, out.states)):
                if pf != our:
                    failures.append(f"Pillow 成片帧 {i} 与本工具回读结果不一致")
            if not any("Pillow" in f for f in failures):
                notes.append("Pillow 逐像素交叉核对：原片与成片全部帧一致 ✓")
            # 目标帧与 Pillow 解码的替换 PNG
            from PIL import Image
            rim = Image.open(args.replacement).convert("RGBA").tobytes()
            if n_frames[args.frame] != rim:
                failures.append("Pillow 解码的成片目标帧与替换 PNG 不一致")
            else:
                notes.append("Pillow 确认成片目标帧 == 替换 PNG ✓")
        except ImportError:
            notes.append("未安装 Pillow，跳过独立交叉验证")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"Pillow 交叉验证异常：{type(exc).__name__}: {exc}")

    print("=" * 72)
    for n in notes:
        print(f"  ✓ {n}")
    if failures:
        print("-" * 72)
        for f in failures:
            print(f"  ✗ FAIL: {f}")
        print("=" * 72)
        print(f"校验未通过：{len(failures)} 项失败")
        return 1
    print("=" * 72)
    print("全部校验通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
