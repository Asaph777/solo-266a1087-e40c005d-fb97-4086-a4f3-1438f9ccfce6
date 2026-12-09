#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成随项目分发的演示/测试样例（仅依赖标准库）。

产出到 samples/：
  local_frame_depends_prev.apng  160x120，3 帧；首帧铺满画布的展厅，
                                第 2、3 帧为局部不透明补丁（SOURCE/NONE），
                                局部帧的合成结果依赖前帧保留的画布内容。
  replacement_160x120.png       与 APNG 同画布的“正确整幅画面”（8 位 RGBA）。
  tail_crc_error.apng            上述 APNG 的尾部 IEND CRC 被破坏。
  tail_truncated.apng            上述 APNG 尾部被截去 18 字节。
  frame_out_of_bounds.apng       含一个 fcTL 区域超出画布的帧。
  replacement_120x80.png        不同画布尺寸的替换图（用于尺寸不一致报错）。
  palette_160x120.png           索引色 PNG（用于格式限制报错）。

用法：python3 scripts/make_samples.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from apng_codec import (  # noqa: E402
    PNG_SIGNATURE,
    FrameSpec,
    encode_apng,
    encode_png,
    make_chunk,
    zlib,
    struct,
)

SAMPLES = ROOT / "samples"
W, H = 160, 120


# --------------------------- 极简像素绘图 ---------------------------

def new_canvas(w: int, h: int, color=(0, 0, 0, 0)) -> bytearray:
    return bytearray(bytes(color) * (w * h))


def px(buf: bytearray, w: int, h: int, x: int, y: int, c) -> None:
    if 0 <= x < w and 0 <= y < h:
        i = (y * w + x) * 4
        buf[i:i + 4] = bytes(c)


def rect(buf, w, h, x0, y0, x1, y1, c) -> None:
    """半开区间 [x0,x1)×[y0,y1)。"""
    for y in range(max(0, y0), min(h, y1)):
        for x in range(max(0, x0), min(w, x1)):
            px(buf, w, h, x, y, c)


def circle(buf, w, h, cx, cy, r, c) -> None:
    for y in range(cy - r, cy + r + 1):
        for x in range(cx - r, cx + r + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                px(buf, w, h, x, y, c)


def vgradient(buf, w, h, y0, y1, top, bottom) -> None:
    vgrad_rect(buf, w, h, 0, y0, w, y1, top, bottom)


def vgrad_rect(buf, w, h, x0, y0, x1, y1, top, bottom) -> None:
    for y in range(max(0, y0), min(h, y1)):
        t = (y - y0) / max(1, (y1 - y0 - 1))
        c = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(4))
        rect(buf, w, h, x0, y, x1, y + 1, c)


def triangle(buf, w, h, x0, y0, x1, y1, x2, y2, c) -> None:
    """填充三角形（扫描线 + 边插值）。"""
    ymin, ymax = min(y0, y1, y2), max(y0, y1, y2)

    def edge_x(ya, xa, yb, xb, y):
        if yb == ya:
            return xa
        return xa + (xb - xa) * (y - ya) / (yb - ya)

    for y in range(ymin, ymax + 1):
        xs = [
            edge_x(y0, x0, y1, x1, y),
            edge_x(y1, x1, y2, x2, y),
            edge_x(y2, x2, y0, x0, y),
        ]
        xa, xb = int(min(xs)), int(max(xs))
        rect(buf, w, h, xa, y, xb + 1, y + 1, c)


# --------------------------- 展厅场景 ---------------------------

BROWN = (88, 58, 36, 255)
DARK_BROWN = (64, 42, 26, 255)
GOLD = (224, 184, 92, 255)


def draw_painting_art(buf, ix, iy, iw, ih, variant: str) -> None:
    """在画框内区绘制画作。ix,iy 为内区左上角。"""
    if variant == "A":  # 首帧里的画：晴天山景
        vgrad_rect(buf, W, H, ix, iy, ix + iw, iy + ih,
                   (135, 180, 215, 255), (196, 224, 238, 255))
        circle(buf, W, H, ix + iw - 10, iy + 8, 4, (250, 214, 80, 255))
        triangle(buf, W, H, ix, iy + ih, ix + 12, iy + 12,
                 ix + 26, iy + ih, (96, 128, 92, 255))
        triangle(buf, W, H, ix + 14, iy + ih, ix + 30, iy + 8,
                 ix + iw, iy + ih, (70, 100, 80, 255))
    elif variant == "B":  # 第 2 帧的“错画”：红色抽象
        rect(buf, W, H, ix, iy, ix + iw, iy + ih, (214, 84, 64, 255))
        circle(buf, W, H, ix + 12, iy + 10, 7, (250, 205, 70, 255))
        triangle(buf, W, H, ix + 4, iy + ih - 2, ix + iw - 6, iy + 4,
                 ix + iw - 2, iy + ih - 2, (40, 30, 46, 255))
        rect(buf, W, H, ix + 2, iy + ih - 6, ix + iw - 2, iy + ih - 2,
             (255, 235, 200, 255))
    elif variant == "C":  # 替换图里的“正确画”：月夜湖畔
        vgrad_rect(buf, W, H, ix, iy, ix + iw, iy + ih,
                    (48, 64, 128, 255), (150, 116, 178, 255))
        circle(buf, W, H, ix + iw - 12, iy + 9, 5, (246, 240, 214, 255))
        circle(buf, W, H, ix + iw - 10, iy + 7, 4, (48, 64, 128, 255))  # 月缺
        triangle(buf, W, H, ix, iy + ih, ix + 10, iy + 16,
                 ix + 24, iy + ih, (38, 52, 88, 255))
        triangle(buf, W, H, ix + 16, iy + ih, ix + 30, iy + 10,
                 ix + iw, iy + ih, (26, 38, 66, 255))
        rect(buf, W, H, ix, iy + ih - 5, ix + iw, iy + ih,
             (70, 96, 140, 255))


def draw_hall(variant: str) -> bytearray:
    buf = new_canvas(W, H)
    # 墙面
    vgradient(buf, W, H, 0, 78, (246, 238, 222, 255), (224, 206, 170, 255))
    # 地板
    vgradient(buf, W, H, 78, H, (198, 172, 128, 255), (172, 146, 102, 255))
    rect(buf, W, H, 0, 76, W, 80, (120, 92, 60, 255))  # 踢脚线
    # 左侧拱门
    rect(buf, W, H, 12, 30, 42, 80, (122, 86, 56, 255))
    circle(buf, W, H, 27, 30, 15, (122, 86, 56, 255))
    rect(buf, W, H, 17, 42, 37, 80, (96, 66, 42, 255))
    circle(buf, W, H, 27, 42, 10, (96, 66, 42, 255))
    px(buf, W, H, 33, 60, GOLD)
    # 画框（外框 58,16 46x42，边框厚 4，内区 62,20 38x34）
    rect(buf, W, H, 58, 16, 104, 58, BROWN)
    rect(buf, W, H, 60, 18, 102, 56, DARK_BROWN)
    rect(buf, W, H, 62, 20, 100, 54, (0, 0, 0, 255))  # 内区底色占位
    draw_painting_art(buf, 62, 20, 38, 34, variant)
    # 画框高光
    rect(buf, W, H, 58, 16, 104, 18, (120, 84, 52, 255))
    return buf


def draw_wrong_patch() -> bytes:
    """第 2 帧的局部补丁：整幅画框区域 46x42（含边框 + 错画 B）。"""
    pw, ph = 46, 42
    buf = new_canvas(pw, ph)
    rect(buf, pw, ph, 0, 0, pw, ph, BROWN)
    rect(buf, pw, ph, 2, 2, pw - 2, ph - 2, DARK_BROWN)
    rect(buf, pw, ph, 4, 4, pw - 4, ph - 4, (0, 0, 0, 255))
    # 复用同一套绘制逻辑：临时把全局 W/H 改成补丁尺寸不可行，
    # 因此直接在补丁坐标系里重画 B 的内容（内区 4,4,38,34）。
    ix, iy, iw, ih = 4, 4, 38, 34
    rect(buf, pw, ph, ix, iy, ix + iw, iy + ih, (214, 84, 64, 255))
    circle(buf, pw, ph, ix + 12, iy + 10, 7, (250, 205, 70, 255))
    triangle(buf, pw, ph, ix + 4, iy + ih - 2, ix + iw - 6, iy + 4,
             ix + iw - 2, iy + ih - 2, (40, 30, 46, 255))
    rect(buf, pw, ph, ix + 2, iy + ih - 6, ix + iw - 2, iy + ih - 2,
         (255, 235, 200, 255))
    rect(buf, pw, ph, 0, 0, pw, 2, (120, 84, 52, 255))
    return bytes(buf)


def draw_guide_card() -> bytes:
    """第 3 帧的局部补丁：讲解卡片 40x34，完全不透明。"""
    cw, ch = 40, 34
    buf = new_canvas(cw, ch)
    rect(buf, cw, ch, 0, 0, cw, ch, (255, 248, 230, 255))
    rect(buf, cw, ch, 0, 0, cw, 2, (70, 70, 96, 255))
    rect(buf, cw, ch, 0, ch - 2, cw, ch, (70, 70, 96, 255))
    rect(buf, cw, ch, 0, 0, 2, ch, (70, 70, 96, 255))
    rect(buf, cw, ch, cw - 2, 0, cw, ch, (70, 70, 96, 255))
    circle(buf, cw, ch, 11, 12, 6, (214, 64, 64, 255))   # 定位点
    circle(buf, cw, ch, 11, 12, 2, (255, 240, 240, 255))
    rect(buf, cw, ch, 21, 8, 36, 12, (70, 70, 96, 255))  # 文字行
    rect(buf, cw, ch, 21, 16, 37, 19, (120, 110, 130, 255))
    rect(buf, cw, ch, 4, 24, 36, 27, (120, 110, 130, 255))
    return bytes(buf)


def make_palette_png(path: Path) -> None:
    """生成 8 位索引色（color type 3）非隔行 PNG，用于格式限制测试。"""
    pw, ph = 16, 12
    palette = [
        (246, 238, 222), (224, 206, 170), (198, 172, 128), (172, 146, 102),
        (120, 92, 60), (88, 58, 36), (214, 84, 64), (250, 205, 70),
        (135, 180, 215), (70, 100, 80), (40, 30, 46), (255, 248, 230),
        (70, 70, 96), (214, 64, 64), (96, 66, 42), (0, 0, 0),
    ]
    plte = b"".join(bytes(c) for c in palette)
    raw = bytearray()
    for y in range(ph):
        raw.append(0)  # 无滤波
        for x in range(pw):
            raw.append((x + y) % len(palette))
    ihdr = struct.pack(">IIBBBBB", pw, ph, 8, 3, 0, 0, 0)
    png = (PNG_SIGNATURE + make_chunk(b"IHDR", ihdr)
           + make_chunk(b"PLTE", plte)
           + make_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
           + make_chunk(b"IEND", b""))
    path.write_bytes(png)


def main() -> int:
    SAMPLES.mkdir(parents=True, exist_ok=True)

    hall_a = bytes(draw_hall("A"))
    hall_c = bytes(draw_hall("C"))
    wrong_patch = draw_wrong_patch()
    card = draw_guide_card()

    # 主样例：局部帧依赖前帧
    specs = [
        FrameSpec(rgba=hall_a, width=W, height=H, x=0, y=0,
                  delay_num=100, delay_den=100),          # 1.00s 首帧
        FrameSpec(rgba=wrong_patch, width=46, height=42, x=58, y=16,
                  delay_num=80, delay_den=100),           # 0.80s 局部错画
        FrameSpec(rgba=card, width=40, height=34, x=112, y=10,
                  delay_num=120, delay_den=100),         # 1.20s 讲解卡
    ]
    good_apng = encode_apng(W, H, specs, num_plays=0)  # 0 = 无限循环
    (SAMPLES / "local_frame_depends_prev.apng").write_bytes(good_apng)
    (SAMPLES / "replacement_160x120.png").write_bytes(encode_png(hall_c, W, H))

    # 尾部 CRC 损坏：翻转最后一个字节（IEND 的 CRC 末字节）
    crc_bad = bytearray(good_apng)
    crc_bad[-1] ^= 0xFF
    (SAMPLES / "tail_crc_error.apng").write_bytes(bytes(crc_bad))

    # 尾部截断：去掉末尾 18 字节（IEND 12B + 前一 chunk CRC 4B + 数据 2B）
    (SAMPLES / "tail_truncated.apng").write_bytes(good_apng[:-18])

    # 帧越界样例：画布 64x48，第 2 帧区域 60x60@(0,0) 超出下边界
    ow, oh = 64, 48
    f0 = new_canvas(ow, oh, (30, 40, 60, 255))
    rect(f0, ow, oh, 0, 0, ow, oh, (30, 40, 60, 255))
    bad_region = new_canvas(60, 60, (200, 50, 50, 255))
    oob = encode_apng(ow, oh, [
        FrameSpec(rgba=bytes(f0), width=ow, height=oh,
                  delay_num=100, delay_den=100),
        FrameSpec(rgba=bytes(bad_region), width=60, height=60, x=0, y=0,
                  delay_num=100, delay_den=100),
    ], num_plays=1)
    (SAMPLES / "frame_out_of_bounds.apng").write_bytes(oob)

    # 尺寸不匹配的替换图
    other = new_canvas(120, 80)
    vgradient(other, 120, 80, 0, 80, (80, 120, 200, 255), (200, 220, 255, 255))
    circle(other, 120, 80, 90, 26, 12, (255, 220, 120, 255))
    (SAMPLES / "replacement_120x80.png").write_bytes(encode_png(bytes(other), 120, 80))

    # 索引色 PNG（违反 RGBA 限制）
    make_palette_png(SAMPLES / "palette_160x120.png")

    for p in sorted(SAMPLES.iterdir()):
        if p.is_file():
            print(f"{p.name:38s} {p.stat().st_size:8d} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
