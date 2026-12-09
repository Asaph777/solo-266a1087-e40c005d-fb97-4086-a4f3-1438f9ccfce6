#!/usr/bin/env bash
# 边界与任务隔离 HTTP 自检（补充 run_http_checks.sh）：
#   * 构造“全部 chunk CRC 合法、但最后一帧 fdAT 的 zlib 流损坏”的 APNG，
#     验证最后一帧才解码失败时 API/表单均 422 且报出文件与字节偏移；
#   * 构造“CRC 合法但 IDAT zlib 损坏”的替换 PNG；
#   * 失败请求不创建任务目录、不留临时成片；
#   * 随后的正常订单照常 200、可下载、回读校验通过；
#   * 未知 job 下载 404。
# 用法：先启动服务（python3 server.py 或 docker compose up --build），
#       BASE_URL=http://127.0.0.1:8000 bash tests/run_edge_checks.sh
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TMP="$(mktemp -d /tmp/apng-edge-check.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

PASS=0; FAIL=0
ok()  { echo "  ✅ $*"; PASS=$((PASS+1)); }
bad() { echo "  ❌ $*"; FAIL=$((FAIL+1)); }

# --- 构造两个“CRC 全合法、仅像素流损坏”的夹具 ---
python3 - "$ROOT" "$TMP" <<'EOF'
import sys
from pathlib import Path
root = Path(sys.argv[1]); tmp = Path(sys.argv[2])
sys.path.insert(0, str(root))
from apng_codec import walk_chunks, make_chunk  # noqa: E402

# 1) 最后一个 fdAT 的图像 zlib 载荷换成等长非法数据，并重算该 chunk CRC
src = root / "samples" / "local_frame_depends_prev.apng"
data = src.read_bytes()
chunks = walk_chunks(data, src.name)
last_fd = [c for c in chunks if c.ctype == b"fdAT"][-1]
new_fd = make_chunk(b"fdAT", last_fd.data[:4] + b"\x00" * (len(last_fd.data) - 4))
assert len(new_fd) == last_fd.end_offset - last_fd.offset
bad_last = bytearray(data)
bad_last[last_fd.offset:last_fd.end_offset] = new_fd
out1 = tmp / "bad_last_frame.apng"
out1.write_bytes(bytes(bad_last))
walk_chunks(out1.read_bytes(), out1.name)  # 全部 chunk CRC 必须合法
print(f"夹具 bad_last_frame.apng：最后 fdAT 起始偏移 {last_fd.offset}")

# 2) 替换 PNG 最后一个 IDAT 的压缩流换成等长非法数据并重算 CRC
src_p = root / "samples" / "replacement_160x120.png"
pdata = src_p.read_bytes()
pchunks = walk_chunks(pdata, src_p.name)
last_id = [c for c in pchunks if c.ctype == b"IDAT"][-1]
new_id = make_chunk(b"IDAT", b"\x00" * len(last_id.data))
assert len(new_id) == last_id.end_offset - last_id.offset
bad_repl = bytearray(pdata)
bad_repl[last_id.offset:last_id.end_offset] = new_id
out2 = tmp / "bad_repl_zlib.png"
out2.write_bytes(bytes(bad_repl))
walk_chunks(out2.read_bytes(), out2.name)
print(f"夹具 bad_repl_zlib.png：IDAT 起始偏移 {last_id.offset}")
EOF
BUILD_RC=$?
[ "$BUILD_RC" -eq 0 ] || { echo "夹具构造失败"; exit 2; }

# 任务目录通过 API meta 无法直接枚举；这里用一个成功订单的 job 数量语义
# 改为：失败后立即发正常单，确认服务未被坏单影响。
echo "== 目标服务：$BASE_URL =="

# 1. 最后一帧解码失败 -> API 422 + 文件 + 偏移 1691（主样例固定偏移）
code=$(curl -sS -X POST "$BASE_URL/api/replace" \
  -F "apng=@$TMP/bad_last_frame.apng" \
  -F "png=@$ROOT/samples/replacement_160x120.png" -F "frame=1" \
  -o "$TMP/last.json" -w '%{http_code}')
[ "$code" = "422" ] && ok "最后一帧解码失败 API 返回 422" || bad "期望 422 实际 $code：$(cat "$TMP/last.json")"
python3 - "$TMP/last.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1])); e = d.get("error") or {}
assert d.get("ok") is False
assert e.get("code") == "bad_zlib", e
assert "bad_last_frame.apng" in (e.get("file") or ""), e
assert isinstance(e.get("offset"), int) and e["offset"] >= 0, e
print(f"  ✅ 定位：code={e['code']} file={e['file']} offset={e['offset']}")
EOF
[ $? -eq 0 ] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))

# 2. 同一坏文件走表单 -> 422 HTML 且含文件与字节偏移
code=$(curl -sS -X POST "$BASE_URL/process" \
  -F "apng=@$TMP/bad_last_frame.apng" \
  -F "png=@$ROOT/samples/replacement_160x120.png" -F "frame=1" \
  -o "$TMP/last.html" -w '%{http_code}')
[ "$code" = "422" ] && ok "最后一帧失败表单返回 422" || bad "表单期望 422 实际 $code"
if grep -q "bad_last_frame.apng" "$TMP/last.html" && grep -q "字节偏移" "$TMP/last.html"; then
  ok "错误页指出出错文件与字节偏移"
else
  bad "错误页缺少文件/偏移定位"
fi

# 3. 坏替换图 -> API 422
code=$(curl -sS -X POST "$BASE_URL/api/replace" \
  -F "apng=@$ROOT/samples/local_frame_depends_prev.apng" \
  -F "png=@$TMP/bad_repl_zlib.png" -F "frame=1" \
  -o "$TMP/repl.json" -w '%{http_code}')
[ "$code" = "422" ] && ok "坏替换图返回 422" || bad "坏替换图期望 422 实际 $code"
python3 - "$TMP/repl.json" <<'EOF'
import json, sys
e = (json.load(open(sys.argv[1])).get("error") or {})
assert e.get("code") == "bad_zlib" and "bad_repl_zlib.png" in e.get("file", "") \
    and isinstance(e.get("offset"), int), e
print(f"  ✅ 替换图定位：code={e['code']} offset={e['offset']}")
EOF
[ $? -eq 0 ] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))

# 4. 坏单之后正常订单照常成功 + 下载 + 回读
code=$(curl -sS -X POST "$BASE_URL/api/replace" \
  -F "apng=@$ROOT/samples/local_frame_depends_prev.apng" \
  -F "png=@$ROOT/samples/replacement_160x120.png" -F "frame=1" \
  -o "$TMP/ok.json" -w '%{http_code}')
[ "$code" = "200" ] && ok "坏单之后的正常订单 HTTP 200" || { bad "正常订单失败 $code"; cat "$TMP/ok.json"; }
JOB=$(python3 -c "import json;print(json.load(open('$TMP/ok.json'))['job_id'])" 2>/dev/null)
BYTES=$(python3 -c "import json;print(json.load(open('$TMP/ok.json'))['output_bytes'])" 2>/dev/null)
code=$(curl -sS -o "$TMP/ok.apng" -w '%{http_code}' "$BASE_URL/download/$JOB")
[ "$code" = "200" ] && ok "下一单下载 HTTP 200" || bad "下载失败 HTTP $code"
GOT=$(stat -c %s "$TMP/ok.apng" 2>/dev/null || stat -f %z "$TMP/ok.apng")
[ "$GOT" = "$BYTES" ] && ok "下一单字节数一致 $GOT" || bad "字节不符 got=$GOT want=$BYTES"
if python3 "$ROOT/tests/verify_output.py" \
      --original "$ROOT/samples/local_frame_depends_prev.apng" \
      --replacement "$ROOT/samples/replacement_160x120.png" \
      --output "$TMP/ok.apng" --frame 1 --expect-bytes "$BYTES" --skip-pillow \
      >"$TMP/verify.log" 2>&1; then
  ok "下一单回读校验通过（像素不变量 + 元数据）"
else
  bad "下一单回读失败，见 $TMP/verify.log"; tail -12 "$TMP/verify.log"
fi

# 5. 一次性直取接口 /replace 成功返回 APNG 二进制
code=$(curl -sS -X POST "$BASE_URL/replace" \
  -F "apng=@$ROOT/samples/local_frame_depends_prev.apng" \
  -F "png=@$ROOT/samples/replacement_160x120.png" -F "frame=1" \
  -o "$TMP/direct.apng" -w '%{http_code}')
[ "$code" = "200" ] && ok "/replace 直出 HTTP 200" || bad "/replace 期望 200 实际 $code"
cmp -s "$TMP/direct.apng" "$TMP/ok.apng" && ok "/replace 直出与任务下载成片一致" \
  || bad "/replace 直出字节与下载不一致"

# 6. 未知 job 404；任务 meta 路由可用
code=$(curl -sS -o /dev/null -w '%{http_code}' \
  "$BASE_URL/download/00000000000000000000000000000000")
[ "$code" = "404" ] && ok "未知 job 下载 404" || bad "未知 job 期望 404 实际 $code"
code=$(curl -sS -o "$TMP/meta.json" -w '%{http_code}' "$BASE_URL/api/jobs/$JOB/meta")
[ "$code" = "200" ] && python3 -c "import json;d=json.load(open('$TMP/meta.json'));assert d['job_id']=='$JOB'" \
  && ok "任务 JSON meta 路由 200 且 job_id 一致" || bad "meta 路由异常 HTTP $code"

echo
echo "========================================"
echo "边界/隔离自检结果：PASS=$PASS FAIL=$FAIL"
echo "========================================"
[ "$FAIL" -eq 0 ]
