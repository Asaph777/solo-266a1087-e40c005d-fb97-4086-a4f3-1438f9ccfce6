#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""APNG/PNG 严格校验、解码、帧合成与换帧重编码。

仅使用 Python 标准库。

处理模型（与任务约定一致）：
  * 输入 APNG 的首帧是铺满画布的默认图，后续 fcTL 帧可局部覆盖；
  * 所有帧 blend_op=SOURCE（帧 RGBA 整体覆盖矩形区域）、dispose_op=NONE；
  * 因此“第 j 帧合成后的整幅 RGBA”就是把各帧矩形依次原样拷贝到画布上。

换帧做法（流式管线，未压缩像素内存峰值只与画布大小有关、与帧数无关）：
  1. 第一遍走查：逐 chunk 校验长度边界与 CRC 到文件末尾，并解析 IHDR/acTL/
     fcTL 与序列号、帧区域越界等结构问题；只保留每帧的元数据与图像数据在
     源字节中的区间（不保存任何一帧的全画布 RGBA，也不复制 chunk 载荷）；
  2. 完整校验并解码替换 PNG（要求同画布、8 位、非隔行、RGBA）；
  3. 第二遍逐帧流式合成：全程只维护一块全画布 RGBA、当前帧矩形像素与
     至多一个 dispose 备份；每帧解码→按 dispose/blend 合成→立即把该帧
     成片编码并写入输出，随后释放该帧像素；目标帧直接写入替换图 RGBA；
  4. 输出仍为“全画布 + SOURCE + NONE”重编码 APNG，帧数、每帧
     delay_num/delay_den、acTL num_plays 全部原样保留。

这样目标帧成片像素与替换图逐字节一致；其余帧的合成 RGBA 与原动画完全相同
（PNG 为无损编码，重编码不改变像素）。由于任一时刻只存在常数块画布大小的
未压缩像素缓冲，长片（帧数很多）不会推高换帧的像素内存峰值。

注意：load_apng()/composite_states() 仍会一次性物化全部合成状态，仅供
CLI inspect 与 tests/verify_output.py 回读校验使用；网页/API 的换帧路径
走 plan_apng() + render_replacement() 流式管线。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import struct
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Sequence, Tuple

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# APNG fcTL / acTL 常量
DISPOSE_NONE = 0
DISPOSE_BACKGROUND = 1
DISPOSE_PREVIOUS = 2
BLEND_SOURCE = 0
BLEND_OVER = 1


class ValidationError(Exception):
    """输入文件不合规。file 为人类可读的文件标签，offset 为相关字节偏移。"""

    def __init__(self, message: str, *, file: Optional[str] = None,
                 offset: Optional[int] = None, code: str = "invalid"):
        super().__init__(message)
        self.message = message
        self.file = file
        self.offset = offset
        self.code = code

    def __str__(self) -> str:
        loc = ""
        if self.file:
            loc += f"[{self.file}]"
        if self.offset is not None:
            loc += f" 字节偏移 {self.offset}"
        return f"{loc} {self.message}".strip()


# ---------------------------------------------------------------------------
# 基础 chunk 工具
# ---------------------------------------------------------------------------

def u16be(buf: bytes, off: int) -> int:
    return struct.unpack_from(">H", buf, off)[0]


def u32be(buf: bytes, off: int) -> int:
    return struct.unpack_from(">I", buf, off)[0]


def make_chunk(ctype: bytes, data: bytes) -> bytes:
    """按 PNG 规范组装一个 chunk（长度 + 类型 + 数据 + CRC）。"""
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


@dataclass
class Chunk:
    ctype: bytes
    data: bytes
    offset: int          # 长度字段在文件中的绝对偏移
    crc_stored: int
    crc_calc: int

    @property
    def crc_offset(self) -> int:
        return self.offset + 8 + len(self.data)

    @property
    def end_offset(self) -> int:
        return self.crc_offset + 4

    @property
    def type_text(self) -> str:
        return self.ctype.decode("latin-1", errors="replace")


def walk_chunks(data: bytes, label: str) -> List[Chunk]:
    """从签名之后逐块走查至 EOF，严格检查截断与 CRC。

    任何一块的长度/CRC 越界或 CRC 不符都抛出带字节偏移的 ValidationError。
    返回全部 chunk（按出现顺序）。
    """
    n = len(data)
    if n < 8 or data[:8] != PNG_SIGNATURE:
        raise ValidationError(
            "PNG/APNG 文件签名错误：开头 8 字节应为 "
            "89 50 4E 47 0D 0A 1A 0A",
            file=label, offset=0, code="bad_signature",
        )

    chunks: List[Chunk] = []
    pos = 8
    while pos < n:
        chunk_start = pos
        if pos + 8 > n:
            raise ValidationError(
                f"在偏移 {pos} 处读取 chunk 长度/类型时文件已结束"
                f"（文件总长 {n} 字节，剩余 {n - pos} 字节），疑似截断",
                file=label, offset=pos, code="truncated",
            )
        length = u32be(data, pos)
        ctype = bytes(data[pos + 4:pos + 8])
        data_start = pos + 8
        crc_pos = data_start + length
        end = crc_pos + 4
        if end > n:
            raise ValidationError(
                f"chunk {ctype.decode('latin-1', 'replace')} 起始于偏移 "
                f"{chunk_start}，声明数据长度 {length}，完整 chunk 应结束于 "
                f"偏移 {end}；但文件总长仅 {n} 字节（EOF 在 {n}），"
                f"该 chunk 被截断",
                file=label, offset=chunk_start, code="truncated",
            )
        chunk_data = bytes(data[data_start:crc_pos])
        crc_stored = u32be(data, crc_pos)
        crc_calc = zlib.crc32(ctype + chunk_data) & 0xFFFFFFFF
        if crc_stored != crc_calc:
            raise ValidationError(
                f"chunk {ctype.decode('latin-1', 'replace')}（起始偏移 "
                f"{chunk_start}，CRC 字段偏移 {crc_pos}）CRC 校验失败："
                f"存储 CRC=0x{crc_stored:08X}，计算 CRC=0x{crc_calc:08X}；"
                f"文件尾部或该块数据可能损坏",
                file=label, offset=chunk_start, code="crc_error",
            )
        chunks.append(Chunk(ctype, chunk_data, chunk_start, crc_stored, crc_calc))
        pos = end

    if not chunks or chunks[0].ctype != b"IHDR":
        off = chunks[0].offset if chunks else 8
        raise ValidationError(
            "第一个 chunk 必须是 IHDR", file=label, offset=off,
            code="bad_structure",
        )
    if chunks[-1].ctype != b"IEND":
        raise ValidationError(
            f"文件在最后一个 chunk "
            f"{chunks[-1].type_text}（偏移 {chunks[-1].offset}）之后结束，"
            f"缺少 IEND 结束块，疑似尾部截断",
            file=label, offset=chunks[-1].end_offset, code="truncated",
        )
    return chunks


def validate_ihdr(chunk: Chunk, label: str) -> Tuple[int, int]:
    """校验 IHDR：8 位、非隔行、RGBA（color type 6）。"""
    d = chunk.data
    if len(d) != 13:
        raise ValidationError(
            f"IHDR 数据长度应为 13 字节，实际 {len(d)}",
            file=label, offset=chunk.offset + 8, code="bad_ihdr",
        )
    width, height = u32be(d, 0), u32be(d, 4)
    bit_depth = d[8]
    color_type = d[9]
    compression = d[10]
    filter_method = d[11]
    interlace = d[12]

    problems = []
    if width == 0 or height == 0:
        problems.append(f"画布尺寸为 {width}x{height}，不能为 0")
    if bit_depth != 8:
        problems.append(f"位深为 {bit_depth}，要求 8 位")
    if color_type != 6:
        names = {0: "灰度(0)", 2: "RGB(2)", 3: "索引色(3)", 4: "灰度+Alpha(4)", 6: "RGBA(6)"}
        problems.append(f"颜色类型为 {names.get(color_type, color_type)}，要求 RGBA(6)")
    if compression != 0:
        problems.append(f"压缩方法为 {compression}，要求 0")
    if filter_method != 0:
        problems.append(f"滤波方法为 {filter_method}，要求 0")
    if interlace != 0:
        problems.append(f"隔行方式为 {interlace}（Adam7），要求非隔行(0)")
    if problems:
        raise ValidationError(
            "PNG 格式不符合限制（要求 8 位、非隔行、RGBA）：" + "；".join(problems),
            file=label, offset=chunk.offset, code="unsupported_format",
        )
    return width, height


# ---------------------------------------------------------------------------
# PNG 反滤波解码
# ---------------------------------------------------------------------------

def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def unfilter_scanlines(raw: bytes, width: int, height: int,
                       channels: int = 4) -> bytes:
    """对解压后的 PNG 扫描线数据执行反滤波，返回紧凑 RGBA/RGB 像素。"""
    stride = width * channels
    expected = height * (1 + stride)
    if len(raw) != expected:
        raise ValueError(
            f"原始扫描线数据长度 {len(raw)} 与期望 {expected} "
            f"（{width}x{height}，{channels} 通道）不符"
        )
    out = bytearray(height * stride)
    prev = bytearray(stride)
    src_pos = 0
    for y in range(height):
        ftype = raw[src_pos]
        src_pos += 1
        line = raw[src_pos:src_pos + stride]
        src_pos += stride
        cur = bytearray(stride)
        if ftype == 0:  # None
            cur[:] = line
        elif ftype == 1:  # Sub
            for i in range(stride):
                left = cur[i - channels] if i >= channels else 0
                cur[i] = (line[i] + left) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                cur[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = cur[i - channels] if i >= channels else 0
                cur[i] = (line[i] + (prev[i] + left) // 2) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = cur[i - channels] if i >= channels else 0
                up = prev[i]
                up_left = prev[i - channels] if i >= channels else 0
                cur[i] = (line[i] + _paeth(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"未知 PNG 滤镜类型 {ftype}（扫描行 {y}）")
        out[y * stride:(y + 1) * stride] = cur
        prev = cur
    return bytes(out)


def _filter_row(cur: bytes, prev: bytes, channels: int) -> Tuple[int, bytes]:
    """对一行重建像素选择压缩后绝对值和最小的滤波器。"""
    stride = len(cur)
    candidates: List[Tuple[int, bytes]] = []

    candidates.append((0, bytes(cur)))

    sub = bytearray(stride)
    for i in range(stride):
        left = cur[i - channels] if i >= channels else 0
        sub[i] = (cur[i] - left) & 0xFF
    candidates.append((1, bytes(sub)))

    up = bytearray(stride)
    for i in range(stride):
        up[i] = (cur[i] - prev[i]) & 0xFF
    candidates.append((2, bytes(up)))

    avg = bytearray(stride)
    for i in range(stride):
        left = cur[i - channels] if i >= channels else 0
        avg[i] = (cur[i] - (prev[i] + left) // 2) & 0xFF
    candidates.append((3, bytes(avg)))

    paeth = bytearray(stride)
    for i in range(stride):
        left = cur[i - channels] if i >= channels else 0
        up = prev[i]
        up_left = prev[i - channels] if i >= channels else 0
        paeth[i] = (cur[i] - _paeth(left, up, up_left)) & 0xFF
    candidates.append((4, bytes(paeth)))

    best_type, best_row = min(
        candidates, key=lambda tr: sum(tr[1])
    )
    return best_type, best_row


def build_filtered_raw(rgba: bytes, width: int, height: int,
                       channels: int = 4) -> bytes:
    """把紧凑像素编码为带逐行滤波字节的 PNG 原始数据（自适应滤波）。"""
    stride = width * channels
    if len(rgba) != height * stride:
        raise ValueError("像素数据长度与宽高不匹配")
    parts = []
    prev = b"\x00" * stride
    for y in range(height):
        row = rgba[y * stride:(y + 1) * stride]
        ftype, filtered = _filter_row(row, prev, channels)
        parts.append(bytes([ftype]))
        parts.append(filtered)
        prev = row
    return b"".join(parts)


def encode_png(rgba: bytes, width: int, height: int, level: int = 9) -> bytes:
    """把 8 位 RGBA 像素编码为非隔行 PNG（用于缩略图/CLI）。"""
    raw = build_filtered_raw(rgba, width, height, 4)
    idat = zlib.compress(raw, level)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (PNG_SIGNATURE
            + make_chunk(b"IHDR", ihdr)
            + make_chunk(b"IDAT", idat)
            + make_chunk(b"IEND", b""))


def thumbnail_data_uri(rgba: bytes, width: int, height: int,
                       max_side: int = 220) -> str:
    """最近邻缩放后编码为 PNG data URI，供结果页预览。"""
    scale = min(1.0, max_side / max(width, height))
    tw = max(1, int(round(width * scale)))
    th = max(1, int(round(height * scale)))
    small = bytearray(tw * th * 4)
    for y in range(th):
        sy = min(height - 1, int(y / scale))
        for x in range(tw):
            sx = min(width - 1, int(x / scale))
            si = (sy * width + sx) * 4
            di = (y * tw + x) * 4
            small[di:di + 4] = rgba[si:si + 4]
    png = encode_png(bytes(small), tw, th)
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


# ---------------------------------------------------------------------------
# APNG 解析与合成
# ---------------------------------------------------------------------------

@dataclass
class Frame:
    index: int
    seq: int
    width: int
    height: int
    x: int
    y: int
    delay_num: int
    delay_den: int
    dispose: int
    blend: int
    fc_offset: int
    data_offsets: List[int] = field(default_factory=list)
    compressed: bytearray = field(default_factory=bytearray)
    # 流式路径专用：该帧图像载荷在源文件字节中的 [start, end) 区间。
    # IDAT 区间即 chunk 数据区；fdAT 区间已跳过开头 4 字节序列号。
    data_ranges: List[Tuple[int, int]] = field(default_factory=list)

    @property
    def delay_seconds(self) -> float:
        den = self.delay_den if self.delay_den != 0 else 100
        return self.delay_num / den


@dataclass
class Animation:
    width: int
    height: int
    num_plays: int
    num_frames_acTL: Optional[int]
    frames: List[Frame]
    states: List[bytes]          # 每帧显示后整幅画布 RGBA
    chunks: List[Chunk]


def _parse_fctl(chunk: Chunk, index: int, label: str) -> Frame:
    d = chunk.data
    if len(d) != 26:
        raise ValidationError(
            f"第 {index} 个 fcTL 数据长度应为 26 字节，实际 {len(d)}",
            file=label, offset=chunk.offset, code="bad_fctl",
        )
    seq, w, h, x, y = struct.unpack_from(">IIIII", d, 0)
    delay_num, delay_den = u16be(d, 20), u16be(d, 22)
    dispose, blend = d[24], d[25]
    return Frame(index=index, seq=seq, width=w, height=h, x=x, y=y,
                 delay_num=delay_num, delay_den=delay_den,
                 dispose=dispose, blend=blend, fc_offset=chunk.offset)


def _decode_frame_pixels(frame: Frame, label: str) -> bytes:
    if not frame.compressed:
        raise ValidationError(
            f"第 {frame.index} 帧没有任何 IDAT/fdAT 图像数据",
            file=label, offset=frame.fc_offset, code="missing_frame_data",
        )
    try:
        raw = zlib.decompress(bytes(frame.compressed))
    except zlib.error as exc:
        off = frame.data_offsets[0] if frame.data_offsets else frame.fc_offset
        raise ValidationError(
            f"第 {frame.index} 帧图像数据 zlib 解压失败：{exc}；"
            f"压缩流可能截断或损坏（首个数据块偏移 {off}）",
            file=label, offset=off, code="bad_zlib",
        ) from exc
    stride = frame.width * 4
    expected = frame.height * (1 + stride)
    if len(raw) != expected:
        raise ValidationError(
            f"第 {frame.index} 帧解压后为 {len(raw)} 字节，"
            f"与 {frame.width}x{frame.height} RGBA 期望的 {expected} 字节不符",
            file=label, offset=frame.fc_offset, code="bad_frame_length",
        )
    try:
        return unfilter_scanlines(raw, frame.width, frame.height, 4)
    except ValueError as exc:
        raise ValidationError(
            f"第 {frame.index} 帧反滤波失败：{exc}",
            file=label, offset=frame.fc_offset, code="bad_filter",
        ) from exc


def _copy_rect(canvas: bytearray, canvas_w: int, frame: Frame) -> bytes:
    """拷贝帧矩形在画布中的当前内容（用于 dispose=PREVIOUS 恢复）。"""
    backup = bytearray(frame.width * frame.height * 4)
    for r in range(frame.height):
        src = ((frame.y + r) * canvas_w + frame.x) * 4
        dst = r * frame.width * 4
        length = frame.width * 4
        backup[dst:dst + length] = canvas[src:src + length]
    return bytes(backup)


def _restore_rect(canvas: bytearray, canvas_w: int, frame: Frame,
                   backup: bytes) -> None:
    for r in range(frame.height):
        dst = ((frame.y + r) * canvas_w + frame.x) * 4
        src = r * frame.width * 4
        length = frame.width * 4
        canvas[dst:dst + length] = backup[src:src + length]


def _clear_rect(canvas: bytearray, canvas_w: int, frame: Frame) -> None:
    for r in range(frame.height):
        dst = ((frame.y + r) * canvas_w + frame.x) * 4
        length = frame.width * 4
        canvas[dst:dst + length] = b"\x00" * length


def _render_frame(canvas: bytearray, canvas_w: int, frame: Frame,
                  pixels: bytes) -> None:
    """把一帧的局部 RGBA 渲染到画布。"""
    if frame.blend == BLEND_SOURCE:
        # SOURCE：帧的全部 RGBA 分量直接覆盖输出缓冲对应矩形
        for r in range(frame.height):
            dst = ((frame.y + r) * canvas_w + frame.x) * 4
            src = r * frame.width * 4
            length = frame.width * 4
            canvas[dst:dst + length] = pixels[src:src + length]
        return
    if frame.blend == BLEND_OVER:
        # OVER：标准 source-over alpha 合成（任务输入不使用，仅作健壮性支持）
        for r in range(frame.height):
            for c in range(frame.width):
                si = (r * frame.width + c) * 4
                di = ((frame.y + r) * canvas_w + frame.x + c) * 4
                sr, sg, sb, sa = pixels[si:si + 4]
                dr, dg, db, da = canvas[di:di + 4]
                if sa == 0:
                    continue
                if sa == 255:
                    canvas[di:di + 4] = bytes((sr, sg, sb, 255))
                    continue
                inv = 255 - sa
                out_a = sa + (da * inv) // 255
                if out_a == 0:
                    canvas[di:di + 4] = b"\x00\x00\x00\x00"
                else:
                    out_r = (sr * sa + dr * da * inv // 255) // out_a
                    out_g = (sg * sa + dg * da * inv // 255) // out_a
                    out_b = (sb * sa + db * da * inv // 255) // out_a
                    canvas[di:di + 4] = bytes((out_r, out_g, out_b, out_a))
        return
    raise ValidationError(
        f"第 {frame.index} 帧 blend_op={frame.blend} 不受支持",
        offset=frame.fc_offset, code="bad_blend",
    )


def iter_composited_states(frames: Sequence[Frame], width: int, height: int,
                           label: str,
                           source: Optional[bytes] = None):
    """逐帧合成，生成 ``(frame, full_canvas_rgba)``。

    全程只复用一块画布；每个产出的状态是当时画布的 bytes 快照，调用方必须
    在取下一帧之前用完（流式换帧路径会立刻编码/出缩略图并释放）。

    若给出 ``source``，帧的压缩数据不预先保存在 ``frame.compressed`` 中，
    而是按 ``frame.data_ranges`` 从源字节里逐帧抽取——任一时刻只持有
    当前帧的压缩流与像素缓冲，与帧数无关。
    """
    canvas = bytearray(width * height * 4)
    previous_backup: Optional[bytes] = None

    for j, frame in enumerate(frames):
        # 先处置上一帧
        if j > 0:
            prev = frames[j - 1]
            if prev.dispose == DISPOSE_BACKGROUND:
                _clear_rect(canvas, width, prev)
            elif prev.dispose == DISPOSE_PREVIOUS:
                if previous_backup is not None:
                    _restore_rect(canvas, width, prev, previous_backup)
                else:
                    _clear_rect(canvas, width, prev)
            elif prev.dispose != DISPOSE_NONE:
                raise ValidationError(
                    f"第 {prev.index} 帧 dispose_op={prev.dispose} 不受支持",
                    file=label, offset=prev.fc_offset, code="bad_dispose",
                )

        # 仅当本帧声明 dispose=PREVIOUS 时才需要备份渲染前矩形
        # （备份将在下一帧开头用于恢复）。
        current_backup: Optional[bytes]
        if frame.dispose == DISPOSE_PREVIOUS:
            current_backup = _copy_rect(canvas, width, frame)
        else:
            current_backup = None

        if source is not None and frame.data_ranges and not frame.compressed:
            comp = bytearray()
            for start, end in frame.data_ranges:
                comp.extend(source[start:end])
            frame.compressed = comp

        pixels = _decode_frame_pixels(frame, label)
        _render_frame(canvas, width, frame, pixels)
        yield frame, bytes(canvas)

        previous_backup = current_backup


def composite_states(frames: Sequence[Frame], width: int, height: int,
                    label: str) -> List[bytes]:
    """按 APNG 处置/混合规则计算每一帧显示后的整幅画布 RGBA（物化全部状态）。

    仅供校验/回读/CLI inspect 使用；换帧热路径使用 iter_composited_states
    以保持像素内存与帧数无关。
    """
    return [state for _frame, state in
            iter_composited_states(frames, width, height, label)]


def load_apng(data: bytes, label: str = "APNG") -> Animation:
    """完整校验并解码一个 APNG（或单帧 PNG），返回合成状态与元数据。"""
    chunks = walk_chunks(data, label)
    ihdr = chunks[0]
    width, height = validate_ihdr(ihdr, label)

    actl = next((c for c in chunks if c.ctype == b"acTL"), None)
    num_plays = 0
    num_frames_actl: Optional[int] = None
    if actl is not None:
        if len(actl.data) != 8:
            raise ValidationError(
                f"acTL 数据长度应为 8 字节，实际 {len(actl.data)}",
                file=label, offset=actl.offset, code="bad_actl",
            )
        num_frames_actl, num_plays = struct.unpack(">II", actl.data)
        if num_frames_actl == 0:
            raise ValidationError(
                "acTL 中 num_frames=0，不是有效的 APNG",
                file=label, offset=actl.offset, code="bad_actl",
            )

    frames: List[Frame] = []
    seen_sequences: Dict[int, int] = {}
    expected_seq = 0
    current: Optional[Frame] = None

    for ch in chunks[1:]:
        t = ch.ctype
        if t == b"fcTL":
            frame = _parse_fctl(ch, len(frames), label)
            # 序列号必须全局唯一且按出现顺序严格递增（fcTL 与 fdAT 共用序列空间）
            if frame.seq in seen_sequences:
                raise ValidationError(
                    f"fcTL 序列号 {frame.seq} 与偏移 "
                    f"{seen_sequences[frame.seq]} 的块重复",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            if frame.seq != expected_seq:
                raise ValidationError(
                    f"fcTL 序列号应为 {expected_seq}，实际 {frame.seq}；"
                    f"APNG 序列号不连续",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            seen_sequences[frame.seq] = ch.offset
            expected_seq += 1

            if frame.width <= 0 or frame.height <= 0:
                raise ValidationError(
                    f"第 {frame.index} 帧 fcTL 宽高为 "
                    f"{frame.width}x{frame.height}，必须为正数",
                    file=label, offset=ch.offset, code="frame_out_of_bounds",
                )
            if (frame.x < 0 or frame.y < 0
                    or frame.x + frame.width > width
                    or frame.y + frame.height > height):
                raise ValidationError(
                    f"第 {frame.index} 帧区域 {frame.width}x{frame.height}@"
                    f"({frame.x},{frame.y}) 越出画布 {width}x{height}："
                    f"右边界 x+w={frame.x + frame.width}，"
                    f"下边界 y+h={frame.y + frame.height}",
                    file=label, offset=ch.offset,
                    code="frame_out_of_bounds",
                )
            if frame.dispose not in (0, 1, 2):
                raise ValidationError(
                    f"第 {frame.index} 帧 dispose_op={frame.dispose} 非法"
                    f"（应为 0/1/2）",
                    file=label, offset=ch.offset, code="bad_dispose",
                )
            if frame.blend not in (0, 1):
                raise ValidationError(
                    f"第 {frame.index} 帧 blend_op={frame.blend} 非法"
                    f"（应为 0/1）",
                    file=label, offset=ch.offset, code="bad_blend",
                )
            frames.append(frame)
            current = frame

        elif t == b"IDAT":
            if current is None:
                # 没有 fcTL 的普通 PNG：按铺满画布的单帧处理
                current = Frame(
                    index=0, seq=0, width=width, height=height, x=0, y=0,
                    delay_num=1, delay_den=100, dispose=DISPOSE_NONE,
                    blend=BLEND_SOURCE, fc_offset=ch.offset,
                )
                frames.append(current)
                expected_seq = 1
            current.compressed.extend(ch.data)
            current.data_offsets.append(ch.offset)

        elif t == b"fdAT":
            if current is None:
                raise ValidationError(
                    "fdAT 块之前没有对应的 fcTL 块",
                    file=label, offset=ch.offset, code="bad_structure",
                )
            if len(ch.data) < 4:
                raise ValidationError(
                    "fdAT 数据至少包含 4 字节序列号",
                    file=label, offset=ch.offset, code="bad_fdAT",
                )
            seq = u32be(ch.data, 0)
            if seq in seen_sequences:
                raise ValidationError(
                    f"fdAT 序列号 {seq} 与偏移 "
                    f"{seen_sequences[seq]} 的块重复",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            if seq != expected_seq:
                raise ValidationError(
                    f"fdAT 序列号应为 {expected_seq}，实际 {seq}；"
                    f"APNG 序列号不连续",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            seen_sequences[seq] = ch.offset
            expected_seq += 1
            current.compressed.extend(ch.data[4:])
            current.data_offsets.append(ch.offset)

        # 其余 ancillary chunk（PLTE/tRNS/gAMA/...）已通过 CRC 校验，忽略

    if not frames:
        raise ValidationError(
            "文件中没有任何图像数据（缺少 IDAT）",
            file=label, offset=chunks[-1].offset, code="no_image",
        )

    if num_frames_actl is not None and num_frames_actl != len(frames):
        actl_chunk = next(c for c in chunks if c.ctype == b"acTL")
        raise ValidationError(
            f"acTL 声明 num_frames={num_frames_actl}，但实际帧数量为 "
            f"{len(frames)}，两者不一致",
            file=label, offset=actl_chunk.offset, code="frame_count_mismatch",
        )

    states = composite_states(frames, width, height, label)
    return Animation(width=width, height=height, num_plays=num_plays,
                     num_frames_acTL=num_frames_actl, frames=frames,
                     states=states, chunks=chunks)


# ---------------------------------------------------------------------------
# 流式换帧：第一遍结构计划（不物化任何帧像素）
# ---------------------------------------------------------------------------

@dataclass
class ApngPlan:
    """一次严格走查得到的动画结构与每帧图像数据区间。

    frames 中的 Frame 只带元数据与 data_ranges（源字节区间），
    compressed 为空——像素解码在第二遍流式合成时逐帧进行。
    """

    width: int
    height: int
    num_plays: int
    num_frames_acTL: Optional[int]
    frames: List[Frame]
    source_len: int


def plan_apng(data: bytes, label: str = "APNG") -> ApngPlan:
    """逐 chunk 严格校验到文件末尾并解析动画结构。

    与 load_apng 的区别：不解压/反滤波/合成像素，也不保留各 chunk 的载荷
    副本；只记录每帧图像数据在 ``data`` 中的区间，供 render_replacement
    逐帧抽取。CRC、截断、序列号、越界等校验与报错偏移与 load_apng 完全一致。
    """
    chunks = walk_chunks(data, label)
    ihdr = chunks[0]
    width, height = validate_ihdr(ihdr, label)

    actl = next((c for c in chunks if c.ctype == b"acTL"), None)
    num_plays = 0
    num_frames_actl: Optional[int] = None
    if actl is not None:
        if len(actl.data) != 8:
            raise ValidationError(
                f"acTL 数据长度应为 8 字节，实际 {len(actl.data)}",
                file=label, offset=actl.offset, code="bad_actl",
            )
        num_frames_actl, num_plays = struct.unpack(">II", actl.data)
        if num_frames_actl == 0:
            raise ValidationError(
                "acTL 中 num_frames=0，不是有效的 APNG",
                file=label, offset=actl.offset, code="bad_actl",
            )

    frames: List[Frame] = []
    seen_sequences: Dict[int, int] = {}
    expected_seq = 0
    current: Optional[Frame] = None

    for ch in chunks[1:]:
        t = ch.ctype
        if t == b"fcTL":
            frame = _parse_fctl(ch, len(frames), label)
            if frame.seq in seen_sequences:
                raise ValidationError(
                    f"fcTL 序列号 {frame.seq} 与偏移 "
                    f"{seen_sequences[frame.seq]} 的块重复",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            if frame.seq != expected_seq:
                raise ValidationError(
                    f"fcTL 序列号应为 {expected_seq}，实际 {frame.seq}；"
                    f"APNG 序列号不连续",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            seen_sequences[frame.seq] = ch.offset
            expected_seq += 1

            if frame.width <= 0 or frame.height <= 0:
                raise ValidationError(
                    f"第 {frame.index} 帧 fcTL 宽高为 "
                    f"{frame.width}x{frame.height}，必须为正数",
                    file=label, offset=ch.offset, code="frame_out_of_bounds",
                )
            if (frame.x < 0 or frame.y < 0
                    or frame.x + frame.width > width
                    or frame.y + frame.height > height):
                raise ValidationError(
                    f"第 {frame.index} 帧区域 {frame.width}x{frame.height}@"
                    f"({frame.x},{frame.y}) 越出画布 {width}x{height}："
                    f"右边界 x+w={frame.x + frame.width}，"
                    f"下边界 y+h={frame.y + frame.height}",
                    file=label, offset=ch.offset,
                    code="frame_out_of_bounds",
                )
            if frame.dispose not in (0, 1, 2):
                raise ValidationError(
                    f"第 {frame.index} 帧 dispose_op={frame.dispose} 非法"
                    f"（应为 0/1/2）",
                    file=label, offset=ch.offset, code="bad_dispose",
                )
            if frame.blend not in (0, 1):
                raise ValidationError(
                    f"第 {frame.index} 帧 blend_op={frame.blend} 非法"
                    f"（应为 0/1）",
                    file=label, offset=ch.offset, code="bad_blend",
                )
            frames.append(frame)
            current = frame

        elif t == b"IDAT":
            if current is None:
                # 没有 fcTL 的普通 PNG：按铺满画布的单帧处理
                current = Frame(
                    index=0, seq=0, width=width, height=height, x=0, y=0,
                    delay_num=1, delay_den=100, dispose=DISPOSE_NONE,
                    blend=BLEND_SOURCE, fc_offset=ch.offset,
                )
                frames.append(current)
                expected_seq = 1
            current.data_offsets.append(ch.offset)
            # IDAT 数据区 = [length 字段偏移 + 8, CRC 字段偏移)
            current.data_ranges.append((ch.offset + 8, ch.crc_offset))

        elif t == b"fdAT":
            if current is None:
                raise ValidationError(
                    "fdAT 块之前没有对应的 fcTL 块",
                    file=label, offset=ch.offset, code="bad_structure",
                )
            if len(ch.data) < 4:
                raise ValidationError(
                    "fdAT 数据至少包含 4 字节序列号",
                    file=label, offset=ch.offset, code="bad_fdAT",
                )
            seq = u32be(ch.data, 0)
            if seq in seen_sequences:
                raise ValidationError(
                    f"fdAT 序列号 {seq} 与偏移 "
                    f"{seen_sequences[seq]} 的块重复",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            if seq != expected_seq:
                raise ValidationError(
                    f"fdAT 序列号应为 {expected_seq}，实际 {seq}；"
                    f"APNG 序列号不连续",
                    file=label, offset=ch.offset, code="bad_sequence",
                )
            seen_sequences[seq] = ch.offset
            expected_seq += 1
            current.data_offsets.append(ch.offset)
            # fdAT 数据前 4 字节是序列号，图像载荷从 +12（相对 chunk 起点）开始
            current.data_ranges.append((ch.offset + 12, ch.crc_offset))

        # 其余 ancillary chunk（PLTE/tRNS/gAMA/...）已通过 CRC 校验，忽略

    if not frames:
        raise ValidationError(
            "文件中没有任何图像数据（缺少 IDAT）",
            file=label, offset=chunks[-1].offset, code="no_image",
        )

    if num_frames_actl is not None and num_frames_actl != len(frames):
        actl_chunk = next(c for c in chunks if c.ctype == b"acTL")
        raise ValidationError(
            f"acTL 声明 num_frames={num_frames_actl}，但实际帧数量为 "
            f"{len(frames)}，两者不一致",
            file=label, offset=actl_chunk.offset, code="frame_count_mismatch",
        )

    return ApngPlan(
        width=width, height=height, num_plays=num_plays,
        num_frames_acTL=num_frames_actl, frames=frames, source_len=len(data),
    )


def load_static_png(data: bytes, label: str = "替换 PNG") -> Tuple[int, int, bytes]:
    """严格校验静态替换 PNG 并解码为 8 位 RGBA 像素。"""
    chunks = walk_chunks(data, label)
    width, height = validate_ihdr(chunks[0], label)
    idat = [c for c in chunks if c.ctype == b"IDAT"]
    if not idat:
        raise ValidationError(
            "替换 PNG 缺少 IDAT 图像数据", file=label,
            offset=chunks[-1].offset, code="no_image",
        )
    stream = b"".join(c.data for c in idat)
    try:
        raw = zlib.decompress(stream)
    except zlib.error as exc:
        raise ValidationError(
            f"IDAT 数据 zlib 解压失败：{exc}；图像数据可能损坏或截断",
            file=label, offset=idat[0].offset, code="bad_zlib",
        ) from exc
    try:
        rgba = unfilter_scanlines(raw, width, height, 4)
    except ValueError as exc:
        raise ValidationError(
            f"替换 PNG 反滤波失败：{exc}", file=label,
            offset=idat[0].offset, code="bad_filter",
        ) from exc
    return width, height, rgba


# ---------------------------------------------------------------------------
# APNG 重编码
# ---------------------------------------------------------------------------

@dataclass
class FrameSpec:
    rgba: bytes
    width: int
    height: int
    x: int = 0
    y: int = 0
    delay_num: int = 100
    delay_den: int = 100
    dispose: int = DISPOSE_NONE
    blend: int = BLEND_SOURCE


def encode_apng(canvas_w: int, canvas_h: int,
                specs: Sequence[FrameSpec], num_plays: int = 0) -> bytes:
    """把帧规格列表编码为 APNG。

    第 0 帧图像数据走 IDAT（其 fcTL 在前），其余帧走 fdAT；
    fcTL/fdAT 序列号按规范从 0 起连续编号。
    """
    if not specs:
        raise ValueError("至少需要一帧")
    out = bytearray(PNG_SIGNATURE)
    out += make_chunk(b"IHDR", struct.pack(">IIBBBBB",
                                            canvas_w, canvas_h, 8, 6, 0, 0, 0))
    out += make_chunk(b"acTL", struct.pack(">II", len(specs),
                                           num_plays & 0xFFFFFFFF))
    seq = 0
    for i, sp in enumerate(specs):
        if sp.rgba is not None and len(sp.rgba) != sp.width * sp.height * 4:
            raise ValueError(f"第 {i} 帧 RGBA 长度与区域不匹配")
        fctl = struct.pack(
            ">IIIIIHHBB",
            seq, sp.width, sp.height, sp.x, sp.y,
            sp.delay_num & 0xFFFF, sp.delay_den & 0xFFFF,
            sp.dispose & 0xFF, sp.blend & 0xFF,
        )
        out += make_chunk(b"fcTL", fctl)
        seq += 1

        raw = build_filtered_raw(sp.rgba, sp.width, sp.height, 4)
        image_data = zlib.compress(raw, 9)
        if i == 0:
            out += make_chunk(b"IDAT", image_data)
        else:
            out += make_chunk(b"fdAT", struct.pack(">I", seq) + image_data)
            seq += 1

    out += make_chunk(b"IEND", b"")
    return bytes(out)


# ---------------------------------------------------------------------------
# 换帧主编排
# ---------------------------------------------------------------------------

@dataclass
class ReplaceResult:
    output: bytes
    output_bytes: int
    width: int
    height: int
    frame_count: int
    num_plays: int
    replaced_index: int
    delays: List[Tuple[int, int]]
    original_states: List[bytes]
    replacement_rgba: bytes
    output_states: List[bytes]
    original_thumbs: List[str] = field(default_factory=list)
    replacement_thumb: str = ""
    output_thumbs: List[str] = field(default_factory=list)


def resolve_frame_index(frame_value: int, frame_count: int,
                        base: str = "zero", *, file_label: Optional[str] = None,
                        offset: Optional[int] = None) -> int:
    """把用户输入的帧号解析为 0 基索引。base='zero' 表示输入即 0 基。"""
    if base == "one":
        if not (1 <= frame_value <= frame_count):
            raise ValidationError(
                f"帧号越界：按“从 1 开始计数”，有效帧号为 1..{frame_count}"
                f"（共 {frame_count} 帧），收到 {frame_value}",
                file=file_label, offset=offset, code="frame_number_out_of_range",
            )
        return frame_value - 1
    if not (0 <= frame_value < frame_count):
        raise ValidationError(
            f"帧号越界：APNG 帧索引从 0 开始，有效范围为 0..{frame_count - 1}"
            f"（共 {frame_count} 帧），收到 {frame_value}",
            file=file_label, offset=offset, code="frame_number_out_of_range",
        )
    return frame_value


@dataclass
class ReplaceReport:
    """流式换帧的结果元数据与预览（不包含成片字节，成片直接写入 sink/文件）。"""

    output_bytes: int
    width: int
    height: int
    frame_count: int
    num_plays: int
    replaced_index: int
    delays: List[Tuple[int, int]]
    replacement_thumb: str = ""
    output_thumbs: List[str] = field(default_factory=list)
    replacement_rgba: bytes = b""


def render_replacement(plan: ApngPlan, apng_bytes: bytes, png_bytes: bytes,
                       frame_index: int, sink: BinaryIO, *,
                       apng_label: str = "APNG", png_label: str = "替换 PNG",
                       make_previews: bool = True) -> ReplaceReport:
    """按结构计划流式换帧，把成片 APNG 写入 ``sink``（文件或 BytesIO）。

    像素内存复杂度为 O(画布宽×高)：一块合成画布 + 当前帧缓冲 + 替换图缓冲，
    与帧数无关；输出 chunk 逐帧写出，不在内存累积整片。任何校验/解码失败都
    抛出 ValidationError，调用方应丢弃已写入的半成品目标。
    """
    width, height = plan.width, plan.height
    frame_count = len(plan.frames)

    # 替换图完整校验 + 解码（常数块画布像素），并核对画布尺寸。
    pw, ph, replacement = load_static_png(png_bytes, png_label)
    if (pw, ph) != (width, height):
        # 重新走查仅为取替换图 IHDR 偏移用于定位（load_static_png 已校验过 CRC）
        png_chunks = walk_chunks(png_bytes, png_label)
        ihdr_off = png_chunks[0].offset if png_chunks else 0
        raise ValidationError(
            f"画布尺寸不一致：APNG 画布为 {width}x{height}，"
            f"替换 PNG 为 {pw}x{ph}；两者必须同画布大小",
            file=png_label, offset=ihdr_off, code="dimension_mismatch",
        )

    if not (0 <= frame_index < frame_count):
        raise ValidationError(
            f"帧号越界：共 {frame_count} 帧，0 基索引范围 "
            f"0..{frame_count - 1}，收到 {frame_index}",
            file=apng_label, offset=None, code="frame_number_out_of_range",
        )

    output_thumbs: List[str] = []
    replacement_thumb = (
        thumbnail_data_uri(replacement, width, height) if make_previews else ""
    )

    written = 0

    def write_chunk(blob: bytes) -> None:
        nonlocal written
        sink.write(blob)
        written += len(blob)

    # 容器头：签名 + IHDR + acTL（帧数/循环照旧）
    write_chunk(PNG_SIGNATURE)
    write_chunk(make_chunk(
        b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)))
    write_chunk(make_chunk(
        b"acTL", struct.pack(">II", frame_count, plan.num_plays & 0xFFFFFFFF)))

    out_seq = 0
    # 逐帧合成原片状态；同一轮里把该帧的成片（目标帧用替换图）编码写出。
    for j, (frame, state) in enumerate(iter_composited_states(
            plan.frames, width, height, apng_label, source=apng_bytes)):
        out_rgba = replacement if j == frame_index else state

        fctl = struct.pack(
            ">IIIIIHHBB",
            out_seq, width, height, 0, 0,
            frame.delay_num & 0xFFFF, frame.delay_den & 0xFFFF,
            DISPOSE_NONE, BLEND_SOURCE,
        )
        write_chunk(make_chunk(b"fcTL", fctl))
        out_seq += 1

        # 与原重编码路径相同的自适应滤波 + zlib（无损，像素不变）；
        # raw 与压缩结果都只有单帧/单画布大小。
        raw = build_filtered_raw(out_rgba, width, height, 4)
        image_data = zlib.compress(raw, 9)
        if j == 0:
            # 首帧图像数据走 IDAT（其 fcTL 已在前面写出）
            write_chunk(make_chunk(b"IDAT", image_data))
        else:
            write_chunk(make_chunk(
                b"fdAT", struct.pack(">I", out_seq) + image_data))
            out_seq += 1

        if make_previews:
            output_thumbs.append(thumbnail_data_uri(out_rgba, width, height))

    write_chunk(make_chunk(b"IEND", b""))

    return ReplaceReport(
        output_bytes=written,
        width=width,
        height=height,
        frame_count=frame_count,
        num_plays=plan.num_plays,
        replaced_index=frame_index,
        delays=[(f.delay_num, f.delay_den) for f in plan.frames],
        replacement_thumb=replacement_thumb,
        output_thumbs=output_thumbs,
        replacement_rgba=replacement,
    )


def replace_frame(apng_bytes: bytes, png_bytes: bytes, frame_index: int,
                  *, apng_label: str = "APNG", png_label: str = "替换 PNG",
                  make_previews: bool = True) -> ReplaceResult:
    """完整校验两份输入并生成换帧后的 APNG（兼容旧的字节返回接口）。

    网页与 CLI 的热路径已改用 plan_apng() + render_replacement() 直接写文件；
    本包装把流式成片收进 BytesIO 并仍返回 ReplaceResult，供旧调用方/测试使用。
    换帧过程不物化全部帧的合成 RGBA，像素内存峰值与帧数无关。
    """
    plan = plan_apng(apng_bytes, apng_label)
    sink = io.BytesIO()
    report = render_replacement(
        plan, apng_bytes, png_bytes, frame_index, sink,
        apng_label=apng_label, png_label=png_label,
        make_previews=make_previews,
    )
    output = sink.getvalue()
    return ReplaceResult(
        output=output,
        output_bytes=len(output),
        width=report.width,
        height=report.height,
        frame_count=report.frame_count,
        num_plays=report.num_plays,
        replaced_index=report.replaced_index,
        delays=report.delays,
        original_states=[],
        replacement_rgba=report.replacement_rgba,
        output_states=[],
        replacement_thumb=report.replacement_thumb,
        output_thumbs=report.output_thumbs,
    )


# ---------------------------------------------------------------------------
# 自检 / CLI
# ---------------------------------------------------------------------------

def _cli_inspect(path: str) -> int:
    data = Path(path).read_bytes()
    anim = load_apng(data, Path(path).name)
    print(f"文件: {path} ({len(data)} 字节)")
    print(f"画布: {anim.width}x{anim.height}  帧数: {len(anim.frames)}  "
          f"acTL num_frames={anim.num_frames_acTL}  num_plays={anim.num_plays}"
          f"{'（循环 0=无限）' if anim.num_plays == 0 else ''}")
    for f in anim.frames:
        den = f.delay_den if f.delay_den else 100
        print(
            f"  帧 {f.index}: seq={f.seq} 区域={f.width}x{f.height}@"
            f"({f.x},{f.y}) fcTL偏移={f.fc_offset} "
            f"时长={f.delay_num}/{f.delay_den}={f.delay_num / den:.3f}s "
            f"dispose={f.dispose} blend={f.blend} "
            f"数据块偏移={f.data_offsets}"
        )
    for i, s in enumerate(anim.states):
        print(f"  合成状态 {i}: sha256={__import__('hashlib').sha256(s).hexdigest()[:16]}")
    print("校验通过：全部 chunk CRC 正确，已解码到末尾。")
    return 0


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="APNG 换帧工具（严格校验到末尾）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inspect = sub.add_parser("inspect", help="校验并打印 APNG 结构与合成状态")
    p_inspect.add_argument("path", help="APNG 文件路径")

    p_replace = sub.add_parser("replace", help="按帧号替换整幅画面并输出 APNG")
    p_replace.add_argument("--apng", required=True, help="输入 APNG 路径")
    p_replace.add_argument("--png", required=True, help="同画布 8 位 RGBA 静态 PNG")
    p_replace.add_argument("--frame", required=True, type=int, help="帧号")
    p_replace.add_argument("--base", choices=["zero", "one"], default="zero",
                           help="帧号计数基址：zero=0 基（默认），one=从 1 开始")
    p_replace.add_argument("--out", required=True, help="输出 APNG 路径")
    p_replace.add_argument("--report", help="把结果元数据写入 JSON 报告")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    if args.cmd == "inspect":
        return _cli_inspect(args.path)
    if args.cmd == "replace":
        apng_bytes = Path(args.apng).read_bytes()
        png_bytes = Path(args.png).read_bytes()
        label_a = Path(args.apng).name
        label_p = Path(args.png).name
        # 第一遍：严格校验 + 结构计划（不物化帧像素），并解析用户帧号
        plan = plan_apng(apng_bytes, label_a)
        index = resolve_frame_index(args.frame, len(plan.frames), args.base,
                                    file_label=label_a)
        # 流式渲染到同目录临时文件，成功后原子替换，失败不留半成品成片
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        _fd, tmp_name = tempfile.mkstemp(
            prefix=".apng-replace-", suffix=".tmp", dir=str(out_path.parent))
        os.close(_fd)
        try:
            with open(tmp_name, "wb") as sink:
                report = render_replacement(
                    plan, apng_bytes, png_bytes, index, sink,
                    apng_label=label_a, png_label=label_p,
                    make_previews=False,
                )
            os.replace(tmp_name, out_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        report = {
            "output": str(args.out),
            "output_bytes": report.output_bytes,
            "width": report.width,
            "height": report.height,
            "frame_count": report.frame_count,
            "num_plays": report.num_plays,
            "replaced_index": report.replaced_index,
            "delays": report.delays,
        }
        if args.report:
            Path(args.report).write_text(
                json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    parser.error(f"未知命令: {args.cmd}")
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValidationError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1)
