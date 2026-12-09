#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""展馆讲解动画 APNG 换帧工具 —— Flask 网页服务。

路由：
  GET  /                      上传页面
  POST /process               表单提交（成功渲染结果页，失败渲染错误页）
  POST /api/replace           JSON API（multipart 字段同表单）
  GET  /download/<job_id>     下载成片 APNG
  GET  /api/jobs/<job_id>/meta 成片元数据
  GET  /samples/<name>        仓库附带样例文件
  GET  /healthz               健康检查

启动：python3 server.py  （或 docker compose up --build）
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from flask import (
    Flask, abort, jsonify, render_template, request, send_file,
    send_from_directory, url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from apng_codec import (
    ValidationError,
    plan_apng,
    render_replacement,
    resolve_frame_index,
)

BASE_DIR = Path(__file__).resolve().parent
JOBS_DIR = Path(os.environ.get("JOBS_DIR", str(BASE_DIR / "jobs")))
SAMPLES_DIR = Path(os.environ.get("SAMPLES_DIR", str(BASE_DIR / "samples")))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "64"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("apng-replace")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
try:
    app.json.ensure_ascii = False  # Flask 3：JSON 直接输出中文
except AttributeError:  # pragma: no cover - 旧版 Flask
    app.config["JSON_AS_ASCII"] = False


@app.template_filter("human_bytes")
def human_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(round(value))} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num} B"

FRAME_RE = re.compile(r"^[0-9]+$")
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")

SAMPLE_NOTES: Dict[str, str] = {
    "local_frame_depends_prev.apng": "主样例：3 帧 160×120，首帧铺满展厅，后两帧为局部覆盖（第 2 帧是“画错”的红色抽象画）。建议替换帧号 1（0 基）。",
    "replacement_160x120.png": "与主样例同画布的正确整幅画面（月夜湖畔），8 位非隔行 RGBA。",
    "tail_crc_error.apng": "尾部损坏样例：IEND 的 CRC 被翻转，上传应报 CRC 错误与 chunk 字节偏移。",
    "tail_truncated.apng": "尾部截断样例：文件末尾被截去 18 字节，上传应报截断与字节位置。",
    "frame_out_of_bounds.apng": "帧越界样例：第 2 帧区域 60×60 超出 64×48 画布，应报 fcTL 字节偏移。",
    "replacement_120x80.png": "120×80 替换图，用于测试画布尺寸不一致报错。",
    "palette_160x120.png": "索引色 PNG，用于测试“仅限 8 位非隔行 RGBA”格式校验。",
}


# ---------------------------------------------------------------------------
# 业务编排
# ---------------------------------------------------------------------------

def _label(prefix: str, filename: Optional[str]) -> str:
    name = os.path.basename(filename or "").strip()
    name = re.sub(r"[\x00-\x1f]", "_", name)[:120]
    return f"{prefix}「{name}」" if name else prefix


def _parse_frame_field(raw: Optional[str]) -> Tuple[int, str]:
    text = (raw or "").strip()
    if not text:
        raise ValidationError("请填写帧号。", file=None, offset=None,
                               code="missing_frame")
    if not FRAME_RE.match(text):
        raise ValidationError(
            f"帧号必须是非负整数，收到 {text!r}。",
            file=None, offset=None, code="bad_frame_number",
        )
    value = int(text)
    base_raw = (request.form.get("base", "zero") or "zero").strip().lower()
    if base_raw in ("one", "1", "first"):
        base = "one"
    else:
        base = "zero"
    return value, base


def process_uploads() -> Dict[str, Any]:
    """读取并校验两份上传，完成换帧、落盘。返回任务记录与结果对象。"""
    apng_file = request.files.get("apng")
    png_file = request.files.get("png")

    form_errors = []
    if apng_file is None or not apng_file.filename:
        form_errors.append(ValidationError("请选择要修改的 APNG 动画文件。",
                                          code="missing_apng"))
    if png_file is None or not png_file.filename:
        form_errors.append(ValidationError("请选择同画布大小的替换 PNG。",
                                          code="missing_png"))
    if form_errors:
        raise form_errors[0] if len(form_errors) == 1 else ValidationError(
            "；".join(e.message for e in form_errors), code="missing_files")

    frame_value, base = _parse_frame_field(request.form.get("frame"))

    apng_label = _label("APNG 动画文件", apng_file.filename)
    png_label = _label("替换 PNG 文件", png_file.filename)

    apng_bytes = apng_file.read()
    png_bytes = png_file.read()
    if not apng_bytes:
        raise ValidationError("APNG 文件为空。", file=apng_label, offset=0,
                              code="empty_file")
    if not png_bytes:
        raise ValidationError("替换 PNG 文件为空。", file=png_label, offset=0,
                              code="empty_file")

    log.info("收到换帧请求 apng=%s (%d B) png=%s (%d B) frame=%d base=%s",
             apng_file.filename, len(apng_bytes), png_file.filename,
             len(png_bytes), frame_value, base)

    # 第一遍：逐 chunk 严格校验 APNG 到文件末尾（CRC/截断/序列号/越界），
    # 只得到结构计划与帧元数据，不物化任何一帧的全画布像素。
    plan = plan_apng(apng_bytes, apng_label)
    index = resolve_frame_index(frame_value, len(plan.frames), base,
                               file_label=apng_label)

    job_id = uuid.uuid4().hex
    job_dir = JOBS_DIR / job_id
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    # 成片先写到任务目录内的同卷临时文件；只有流式渲染完整成功——包括最后一帧
    # 的解压/反滤波/合成——才原子改名为 job_dir/output.apng 并写 meta。
    # 任何失败都删除临时文件且不创建任务目录，于是下载入口与 /download 均
    # 不存在（422/404），下一单使用新的 job_id 照常处理。
    tmp_path = JOBS_DIR / f".{job_id}.partial.apng"
    try:
        with open(tmp_path, "wb") as sink:
            report = render_replacement(
                plan, apng_bytes, png_bytes, index, sink,
                apng_label=apng_label, png_label=png_label,
                make_previews=True,
            )
        job_dir.mkdir(parents=True, exist_ok=True)
        output_path = job_dir / "output.apng"
        os.replace(tmp_path, output_path)
    except BaseException:
        try:
            if tmp_path.is_file():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    output_name = f"apng_replaced_frame{index}.apng"

    meta = {
        "job_id": job_id,
        "output_name": output_name,
        "output_bytes": report.output_bytes,
        "width": report.width,
        "height": report.height,
        "frame_count": report.frame_count,
        "num_plays": report.num_plays,
        "replaced_index": report.replaced_index,
        "frame_input": frame_value,
        "frame_base": base,
        "delays": [{"delay_num": n, "delay_den": d} for n, d in report.delays],
        "source_apng": os.path.basename(apng_file.filename or ""),
        "source_png": os.path.basename(png_file.filename or ""),
        "download_url": url_for("download_job", job_id=job_id),
    }
    (job_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("任务 %s 完成：成片 %d 字节，帧 %d/%d，循环 %d",
             job_id, report.output_bytes, index, report.frame_count,
             report.num_plays)
    return {"meta": meta, "report": report, "job_dir": job_dir}


def error_payload(exc: ValidationError) -> Dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": exc.code,
            "file": exc.file,
            "offset": exc.offset,
            "message": exc.message,
            "location": (
                f"{exc.file or '表单'}｜字节偏移 {exc.offset}"
                if exc.offset is not None
                else (exc.file or "表单")
            ),
        },
    }


# ---------------------------------------------------------------------------
# 页面与 API
# ---------------------------------------------------------------------------

@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok", "service": "apng-frame-replace"})


@app.get("/")
def index():
    samples = []
    if SAMPLES_DIR.is_dir():
        for p in sorted(SAMPLES_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in (".apng", ".png"):
                samples.append({
                    "name": p.name,
                    "size": p.stat().st_size,
                    "url": url_for("sample_file", name=p.name),
                    "note": SAMPLE_NOTES.get(p.name, ""),
                })
    return render_template(
        "index.html",
        samples=samples,
        max_upload_mb=MAX_UPLOAD_MB,
        frame_value="1",
        frame_base="zero",
        errors=[],
        result=None,
    )


@app.post("/process")
def process_form():
    try:
        job = process_uploads()
    except ValidationError as exc:
        log.warning("换帧失败：%s", exc)
        return render_template(
            "index.html",
            samples=_sample_list(),
            max_upload_mb=MAX_UPLOAD_MB,
            frame_value=(request.form.get("frame") or ""),
            frame_base=(request.form.get("base") or "zero"),
            errors=[error_payload(exc)["error"]],
            result=None,
        ), 422

    meta = job["meta"]
    return render_template(
        "result.html",
        meta=meta,
        result=job["report"],
        download_url=meta["download_url"],
        back_url=url_for("index"),
    )


@app.post("/api/replace")
def api_replace():
    try:
        job = process_uploads()
    except ValidationError as exc:
        log.warning("API 换帧失败：%s", exc)
        return jsonify(error_payload(exc)), 422
    meta = job["meta"]
    return jsonify({"ok": True, **meta})


@app.post("/replace")
def replace_direct():
    """一次性接口：成功直接返回成片 APNG 二进制（适合脚本/curl 直接保存）；
    失败返回 422 JSON（含文件与字节偏移）。任务同样落盘，可经 /download/<job_id> 取。"""
    try:
        job = process_uploads()
    except ValidationError as exc:
        log.warning("直接换帧接口失败：%s", exc)
        return jsonify(error_payload(exc)), 422
    meta = job["meta"]
    output_path = job["job_dir"] / "output.apng"
    return send_file(
        output_path,
        mimetype="image/apng",
        as_attachment=True,
        download_name=meta["output_name"],
    )


@app.get("/download/<job_id>")
def download_job(job_id: str):
    if not JOB_ID_RE.match(job_id or ""):
        abort(404)
    job_dir = JOBS_DIR / job_id
    out = job_dir / "output.apng"
    if not out.is_file():
        abort(404)
    meta_path = job_dir / "meta.json"
    download_name = f"apng_replaced_frame.apng"
    if meta_path.is_file():
        try:
            download_name = json.loads(meta_path.read_text(encoding="utf-8")).get(
                "output_name", download_name)
        except (json.JSONDecodeError, OSError):
            pass
    return send_from_directory(
        job_dir, "output.apng",
        mimetype="image/apng",
        as_attachment=True,
        download_name=download_name,
    )


@app.get("/api/jobs/<job_id>/meta")
def job_meta(job_id: str):
    if not JOB_ID_RE.match(job_id or ""):
        abort(404)
    meta_path = JOBS_DIR / job_id / "meta.json"
    if not meta_path.is_file():
        abort(404)
    return jsonify(json.loads(meta_path.read_text(encoding="utf-8")))


@app.get("/samples/<path:name>")
def sample_file(name: str):
    if not SAMPLES_DIR.is_dir():
        abort(404)
    return send_from_directory(SAMPLES_DIR, name)


@app.errorhandler(413)
def too_large(_exc: RequestEntityTooLarge):
    msg = f"上传内容超过上限 {MAX_UPLOAD_MB} MB（两份文件合计）。"
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": {
            "code": "too_large", "file": "上传", "offset": None,
            "message": msg, "location": "上传大小"}}), 413
    # 此处不要再访问 request.form/files，否则可能再次触发 413
    return render_template(
        "index.html", samples=_sample_list(), max_upload_mb=MAX_UPLOAD_MB,
        frame_value="", frame_base="zero",
        errors=[{"code": "too_large", "file": "上传", "offset": None,
                 "message": msg, "location": "上传大小"}],
        result=None,
    ), 413


@app.errorhandler(404)
def not_found(_exc):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": {
            "code": "not_found", "message": "资源不存在"}}), 404
    return ("<h1>404</h1><p>页面或任务不存在。</p>"
            "<p><a href='/'>返回上传页</a></p>"), 404


def _sample_list():
    samples = []
    if SAMPLES_DIR.is_dir():
        for p in sorted(SAMPLES_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in (".apng", ".png"):
                samples.append({
                    "name": p.name,
                    "size": p.stat().st_size,
                    "url": url_for("sample_file", name=p.name),
                    "note": SAMPLE_NOTES.get(p.name, ""),
                })
    return samples


if __name__ == "__main__":
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    log.info("APNG 换帧服务启动：http://%s:%d （jobs=%s samples=%s）",
             HOST, PORT, JOBS_DIR, SAMPLES_DIR)
    app.run(host=HOST, port=PORT, threaded=True)
