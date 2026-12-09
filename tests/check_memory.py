#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""换帧内存缩放回归测试（仅标准库）。

任务核心要求：换帧时的“未压缩像素内存峰值”不随帧数增长。
旧实现把每一帧的全画布 RGBA 状态都保存在 ``Animation.states`` 里，
峰值像素内存 ≈ 帧数 × 画布宽 × 高 × 4，长片会线性上涨。

本测试生成同一画布、帧数不同的两个长 APNG（+ 同尺寸替换 PNG），
分别在**独立子进程**中走与网页/CLI 相同的流式管线
（``plan_apng`` + ``render_replacement`` 写临时文件，不生成预览），
用子进程自身的 ``/proc/self/status VmHWM``（Linux 峰值 RSS；
非 Linux 回退 ru_maxrss）度量，断言帧数翻数倍后峰值增量仍在很小的
常数范围内。

用法：python3 tests/check_memory.py
退出码 0 = 通过；非 0 = 内存随帧数增长（或管线失败）。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from apng_codec import FrameSpec, encode_apng, encode_png  # noqa: E402

W, H = 320, 240
N_SMALL, N_LARGE = 12, 60
# 允许的峰值 RSS 增量（KB）。流式管线只保留常数块画布像素缓冲 + O(N) 极小的
# 帧元数据/区间；实测增量接近 0。若有人重新物化全部帧 RGBA，仅多出的
# (N_LARGE-N_SMALL)*W*H*4 ≈ 14.7 MB 像素就会远超此阈值。
DELTA_LIMIT_KB = 6 * 1024

WORKER = r"""
import os, sys, tempfile
from pathlib import Path
root, apng_path, png_path, frame = sys.argv[1:5]
sys.path.insert(0, root)
import apng_codec as codec  # noqa: E402

apng = open(apng_path, "rb").read()
png = open(png_path, "rb").read()
plan = codec.plan_apng(apng, "APNG")
fd, tmp = tempfile.mkstemp(prefix="memcheck-", suffix=".apng")
os.close(fd)
try:
    with open(tmp, "wb") as sink:
        report = codec.render_replacement(
            plan, apng, png, int(frame), sink, make_previews=False)
finally:
    try:
        os.unlink(tmp)
    except OSError:
        pass

# 本 worker 由生成夹具的父进程 fork+exec 启动，getrusage 的 ru_maxrss 会
# 继承父进程高水位；/proc 的 VmHWM 只统计 exec 后当前进程自身的 RSS 峰值
# （目标环境为 Linux 容器；非 Linux 回退 ru_maxrss）。
hwm_kb = None
try:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            hwm_kb = int(line.split()[1])
            break
except OSError:
    hwm_kb = None
if hwm_kb is None:
    import resource
    hwm_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print(f"MEMHWM_KB={hwm_kb}")
print(f"FRAMES={report.frame_count} OUT_BYTES={report.output_bytes}")
"""


def draw_frame(j: int, w: int, h: int) -> bytes:
    r0 = (40 + (j * 13) % 180) & 0xFF
    g0 = (60 + (j * 7) % 160) & 0xFF
    b0 = (90 + (j * 17) % 150) & 0xFF
    buf = bytearray(bytes((r0, g0, b0, 255)) * (w * h))
    rw = rh = 24
    x = (j * 37) % max(1, w - rw)
    y = (j * 53) % max(1, h - rh)
    patch = bytes(((j * 29) & 0xFF, (255 - r0) & 0xFF,
                   (255 - b0) & 0xFF, 255)) * rw
    for yy in range(rh):
        off = ((y + yy) * w + x) * 4
        buf[off:off + rw * 4] = patch
    line = bytes(((j * 3) & 0xFF, 255, (j * 5) & 0xFF, 255)) * w
    off = (j * 11) % h * w * 4
    buf[off:off + w * 4] = line
    return bytes(buf)


def make_fixtures(work: Path) -> tuple[Path, Path, Path]:
    repl = bytearray(bytes((10, 20, 40, 255)) * (W * H))
    patch = bytes((240, 220, 120, 255)) * (W // 3)
    for yy in range(H // 4):
        off = (H // 8 + yy) * W * 4 + (W // 3) * 4
        repl[off:off + (W // 3) * 4] = patch
    png_path = work / f"repl_{W}x{H}.png"
    png_path.write_bytes(encode_png(bytes(repl), W, H))

    paths = {}
    for n in (N_SMALL, N_LARGE):
        specs = [
            FrameSpec(rgba=draw_frame(j, W, H), width=W, height=H,
                      delay_num=100, delay_den=100)
            for j in range(n)
        ]
        apng_path = work / f"long_{n}_{W}x{H}.apng"
        apng_path.write_bytes(encode_apng(W, H, specs, num_plays=0))
        paths[n] = apng_path
    return paths[N_SMALL], paths[N_LARGE], png_path


def run_worker(apng_path: Path, png_path: Path, frame: int) -> tuple[int, int, int]:
    proc = subprocess.run(
        [sys.executable, "-c", WORKER, str(ROOT), str(apng_path),
         str(png_path), str(frame)],
        capture_output=True, text=True, timeout=600,
    )
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        raise AssertionError(f"内存测量子进程失败（exit {proc.returncode}）")
    hwm_kb = frames = out_bytes = None
    for line in proc.stdout.splitlines():
        if line.startswith("MEMHWM_KB="):
            hwm_kb = int(line.split("=", 1)[1])
        elif line.startswith("FRAMES="):
            parts = dict(part.split("=", 1) for part in line.split())
            frames = int(parts["FRAMES"])
            out_bytes = int(parts["OUT_BYTES"])
    assert hwm_kb is not None and frames is not None and out_bytes
    return hwm_kb, frames, out_bytes


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="apng-memcheck-"))
    print(f"工作目录：{work}")
    print(f"画布 {W}x{H}（单帧 RGBA {W * H * 4 / 1024:.0f} KiB）；"
          f"帧数 {N_SMALL} vs {N_LARGE}（{N_LARGE / N_SMALL:.1f}x）")
    apng_s, apng_l, png_path = make_fixtures(work)

    hwm_s, f_s, out_s = run_worker(apng_s, png_path, N_SMALL // 2)
    hwm_l, f_l, out_l = run_worker(apng_l, png_path, N_LARGE // 2)
    delta = hwm_l - hwm_s

    print(f"  N={N_SMALL:3d}: 子进程自身峰值 RSS(VmHWM)={hwm_s / 1024:.1f} MB "
          f"frames={f_s} out={out_s} B")
    print(f"  N={N_LARGE:3d}: 子进程自身峰值 RSS(VmHWM)={hwm_l / 1024:.1f} MB "
          f"frames={f_l} out={out_l} B")
    print(f"  峰值 RSS 增量 = {delta / 1024:+.2f} MB（阈值 "
          f"{DELTA_LIMIT_KB / 1024:.0f} MB）")

    failures = []
    if f_s != N_SMALL or f_l != N_LARGE:
        failures.append(f"子进程报告帧数不符：{f_s}/{f_l}，期望 {N_SMALL}/{N_LARGE}")
    if delta > DELTA_LIMIT_KB:
        failures.append(
            f"峰值内存随帧数显著增长：N={N_SMALL}→{N_LARGE} 时峰值 RSS 增加 "
            f"{delta / 1024:.2f} MB，超过阈值 {DELTA_LIMIT_KB / 1024:.0f} MB；"
            f"换帧路径可能仍在物化全部帧 RGBA")
    if failures:
        for msg in failures:
            print(f"  ❌ {msg}")
        print("内存缩放回归测试未通过 ✅")
        return 1
    print("  ✅ 未压缩像素内存峰值不随帧数增长（流式管线 O(画布) 像素缓冲）")
    print("内存缩放回归测试通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
