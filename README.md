# 展馆讲解动画 · APNG 单帧替换工作台

一个 Flask 网页工具：上传**展馆讲解 APNG** 和一张**同画布大小的 8 位非隔行 RGBA 静态 PNG**，
按帧号把某一帧的整幅画面换成替换图，下载可播放的新 APNG。

核心保证：

- 新（被替换）帧的成片像素与替换 PNG **逐字节一致**（PNG 无损）；
- 其余各帧**合成后的整幅 RGBA 像素保持原样**；
- **帧数、每帧时长（`delay_num/delay_den`）、循环次数（`acTL num_plays`）照旧**；
- 两份输入都**逐 chunk 校验到文件末尾**（长度边界 + 每块 CRC + 全流解压/反滤波/合成），
  全部通过后才生成任务、开放下载；
- 遇到**截断、CRC 错误、帧区域越界**，返回/显示**文件名与字节偏移**；
- 结果页与 API 都给出**成片字节数**。

## 工作原理

任务约定输入动画的语义为：首帧是铺满画布的默认图，后续帧可局部覆盖，
所有帧 `blend_op=SOURCE`（帧 RGBA 整体覆盖矩形）、`dispose_op=NONE`。
因此第 j 帧显示的整幅画布，就是把各帧矩形依次原样拷贝到画布上的结果。

工具的处理管线（`apng_codec.py`，仅用 Python 标准库）：

1. **严格走查 chunk**：校验 PNG 签名；逐块读取长度/类型/数据/CRC，任何
   越界（截断）或 CRC 不符都抛出带绝对字节偏移的错误；一直走到 `IEND` 之后。
2. **格式门槛**：`IHDR` 必须为 8 位、颜色类型 6（RGBA）、压缩/滤波方法 0、非隔行。
3. **解析 APNG 控制块**：`acTL`（帧数/循环）、每帧 `fcTL`（序号、区域、
   延时、dispose/blend）、`IDAT/fdAT` 图像流；校验序列号连续唯一、
   fcTL 区域不越出画布。
4. **完整解码**：zlib 解压 + 五种 PNG 反滤波（None/Sub/Up/Average/Paeth），
   按 SOURCE/NONE（并兼容 OVER 与其他 dispose）合成出每一帧的全画布 RGBA 状态。
5. **换帧**：把目标帧的合成状态整体替换为替换 PNG 解码出的 RGBA
   （先校验两者画布宽高一致）。
6. **无损重编码**：把全部帧以**全画布 + SOURCE + NONE** 重新编码为 APNG，
   保留原始每帧延时与 `num_plays`，序列号按规范从 0 连续编号。

> 为什么“重编码全部合成帧”而不是只替换某块 chunk？因为目标帧之前的帧不受影响；
> 而目标帧之后的局部帧是叠加在画布上的——若只做 chunk 级手术，换了底图后
> 后续局部帧之外的像素会随之改变，无法满足“其余帧合成整幅 RGBA 保持原样”。
> 先扁平化出每帧合成状态、再逐帧全画布重编码，可以对任意目标帧严格满足两条像素不变量。

## 目录结构

```
.
├── server.py                 # Flask 服务：页面 / 表单 / JSON API / 下载 / 样例路由
├── apng_codec.py             # 严格校验、解码合成、换帧、APNG 编码与 CLI
├── requirements.txt          # Flask
├── Dockerfile                # python:3.12-slim + 非 root 用户 + healthcheck
├── docker-compose.yml        # 一键启动（端口 8000，任务目录命名卷）
├── .dockerignore
├── templates/
│   ├── index.html            # 上传页（含错误定位、样例列表、API 示例）
│   └── result.html           # 结果页（成片字节数、元数据、逐帧预览、下载）
├── static/style.css
├── samples/                   # 随附样例（见下表）
├── scripts/make_samples.py  # 重新生成全部样例（纯标准库）
└── tests/
    ├── verify_output.py      # 成片回读校验（本工具解码 + Pillow 独立交叉核对）
    └── run_http_checks.sh    # 对运行中的服务跑完整 HTTP 自检
```

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 端口可用 `HOST_PORT` 覆盖，例如 `HOST_PORT=8080 docker compose up --build`；
- 任务成片保存在命名卷 `apng-frame-replace-jobs` 的 `/data/jobs/<job_id>/`，
  容器内服务监听 `0.0.0.0:8000`；
- 镜像内置 `HEALTHCHECK`（访问 `/healthz`）。

## 本地直接运行（不使用 Docker）

```bash
python3 -m pip install -r requirements.txt   # 仅需 Flask
python3 server.py                            # http://localhost:8000
```

可选环境变量：`PORT`（默认 8000）、`JOBS_DIR`（默认 `./jobs`）、
`SAMPLES_DIR`（默认 `./samples`）、`MAX_UPLOAD_MB`（默认 64，两份文件合计）。

## 网页使用

1. 打开首页；
2. 选择 APNG 与同画布的替换 PNG；
3. 填写帧号并选择计数方式：
   - **0 基索引（默认）**：`0` = 首帧（默认图），与 APNG 中 fcTL 帧顺序一致；
   - **从 1 开始**：`1` = 首帧；
4. 点击“校验并生成成片”。成功后结果页显示**成片字节数**、帧数/时长/循环、
   替换帧标记与逐帧预览，并提供下载按钮；
5. 校验失败时页面红色面板逐条给出 **文件标签、字节偏移、错误原因与错误码**。

### HTTP API

```bash
# 成功
curl -sS -X POST http://localhost:8000/api/replace \
  -F "apng=@samples/local_frame_depends_prev.apng" \
  -F "png=@samples/replacement_160x120.png" \
  -F "frame=1" -F "base=zero"
# => {"ok": true, "job_id": "...", "output_bytes": 3974,
#     "frame_count": 3, "num_plays": 0, "replaced_index": 1,
#     "delays": [...], "download_url": "/download/<job_id>", ...}

curl -OJ http://localhost:8000/download/<job_id>

# 一次性直取成片二进制（成功即 APNG 文件流，失败仍为 422 JSON）
curl -sS -X POST http://localhost:8000/replace \
  -F "apng=@samples/local_frame_depends_prev.apng" \
  -F "png=@samples/replacement_160x120.png" \
  -F "frame=1" -F "base=zero" -o /tmp/direct.apng

# 失败（HTTP 422，/api/replace 与 /replace 均返回同样的错误结构）
# {"ok": false, "error": {"code": "crc_error",
#   "file": "APNG 动画文件「tail_crc_error.apng」", "offset": 1924,
#   "message": "chunk IEND（起始偏移 1924 ...）CRC 校验失败 ..."}}
```

表单路由 `POST /process` 字段相同，返回 HTML 结果页或错误页（422）。
其他路由：`GET /healthz`、`POST /replace`（直接返回 APNG）、
`GET /api/jobs/<job_id>/meta`、`GET /samples/<name>`。

### 命令行

```bash
python3 apng_codec.py inspect samples/local_frame_depends_prev.apng

python3 apng_codec.py replace \
  --apng samples/local_frame_depends_prev.apng \
  --png  samples/replacement_160x120.png \
  --frame 1 --base zero \
  --out /tmp/out.apng --report /tmp/report.json
# 坏文件时退出码 1，stderr 输出 [文件名] 字节偏移 N：原因
```

## 随附样例

| 文件 | 说明 | 预期 |
| --- | --- | --- |
| `samples/local_frame_depends_prev.apng` | 160×120，3 帧；首帧铺满展厅（拱门+山景画），帧 1 是 46×42 局部“错画”补丁（红色抽象），帧 2 是 40×34 讲解卡；均 SOURCE/NONE；延时 1.00s/0.80s/1.20s，`num_plays=0` 无限循环 | 校验通过；建议替换 **帧 1（0 基）**，即“画错的第 2 帧” |
| `samples/replacement_160x120.png` | 同画布 160×120 的正确整幅画面（月夜湖畔），8 位非隔行 RGBA | 与主样例配套 |
| `samples/tail_crc_error.apng` | 主样例尾部 IEND 的 CRC 末字节被翻转 | 报 `crc_error`，偏移 = IEND 块起始（当前文件为 **1924**） |
| `samples/tail_truncated.apng` | 主样例尾部截去 18 字节 | 报 `truncated`，定位到最后一个 fdAT 块（当前偏移 **1691**，EOF=1918） |
| `samples/frame_out_of_bounds.apng` | 64×48 画布，第 2 帧 fcTL 区域 60×60@(0,0) 越出下边界 | 报 `frame_out_of_bounds`，fcTL 偏移 **189** |
| `samples/replacement_120x80.png` | 120×80 替换图 | 报 `dimension_mismatch` |
| `samples/palette_160x120.png` | 8 位索引色（color type 3）PNG | 报 `unsupported_format`（要求 RGBA） |

> 字节偏移会随样例重新生成而变化；以实际报错信息中的数字为准。
> 重新生成样例：`python3 scripts/make_samples.py`（纯标准库）。

## 错误码与定位

| code | 含义 | offset 位置 |
| --- | --- | --- |
| `bad_signature` | PNG 签名错误 | 0 |
| `truncated` | chunk 头/数据/CRC 越界、缺 IEND、替换流截断 | 问题 chunk 起始偏移（消息内含 EOF 与应结束位置） |
| `crc_error` | chunk CRC 不符（数据或 CRC 损坏） | 问题 chunk 起始偏移（消息内含 CRC 字段偏移与双 CRC 值） |
| `frame_out_of_bounds` | fcTL 区域宽高/坐标越出画布或宽高为 0 | fcTL chunk 起始偏移 |
| `unsupported_format` | 非 8 位 / 非 RGBA / 隔行 / 压缩或滤波方法非 0 | IHDR chunk 起始偏移（8） |
| `dimension_mismatch` | 替换图与 APNG 画布不同 | 替换图 IHDR 偏移（8） |
| `frame_number_out_of_range` | 表单帧号超出帧数（无文件字节位置，`offset=null`） | — |
| `bad_frame_number` / `missing_*` | 表单输入缺失或非整数 | — |

## 自检与验证

```bash
# 1) 核心/成片像素不变量（可选安装 Pillow 做独立解码交叉核对）
python3 tests/verify_output.py \
  --original samples/local_frame_depends_prev.apng \
  --replacement samples/replacement_160x120.png \
  --output /tmp/out.apng --frame 1 --expect-bytes 3974

# 2) 起服务后跑完整 HTTP 自检（正常流程 + 下载回读 + 坏文件矩阵）
python3 server.py &            # 或 docker compose up --build
BASE_URL=http://127.0.0.1:8000 bash tests/run_http_checks.sh
```

本仓库在交付前已实际执行的验证（Python 3.11 + Flask 3.1.3，
Pillow 13.0 作为独立解码器；Docker 守护进程在构建沙箱中不可用，
故 Compose 栈未在该沙箱内实际 `up`，应用以同一入口 `python server.py` 实测）：

- `tests/run_http_checks.sh` 全绿（18 项）：健康检查、首页样例、API 换帧、
  下载字节一致、`verify_output.py` 全部像素/元数据断言、HTML 结果页字节数、
  1 基/0 基帧号映射、六类坏文件 422 且带文件与偏移、样例路由与路径穿越 404；
- 回读校验：成片 3 帧、`num_plays=0`、延时 `[100/100, 80/100, 120/100]` 与原片一致；
  帧 1 与替换 PNG 76800 字节 RGBA 完全相同；帧 0/2 合成状态与原片逐字节相同；
  Pillow 独立解码原片/成片逐像素一致，并确认 Pillow 读到的目标帧等于替换图；
- 坏文件实测报错偏移：CRC（IEND @1924）、截断（fdAT @1691）、
  帧越界（fcTL @189）、索引色/16 位/隔行 PNG（IHDR @8）、尺寸不一致（@8）、
  坏签名（@0）、fdAT 数据翻转 CRC（@1327）、替换 PNG 截断（IDAT @33）；
- 另测：`POST /replace` 直出 APNG（响应头 `image/apng` + 附件名，
  字节与 CLI 产物 `cmp` 一致，坏文件返回 422 JSON）；1 MB 上限实例下
  超限上传在 API 与表单两条路径均返回友好 413；样例重复生成字节确定性一致；
  `docker compose config`（含 `HOST_PORT` 覆盖插值）校验通过。

## 已实现 / 已验证 / 未完成

**已实现**

- Flask 网页（上传、帧号与计数基址、错误定位、结果页成片字节数与逐帧预览、下载）；
- 纯标准库 APNG/PNG 严格校验到末尾（截断/CRC/越界/格式/尺寸，均带文件与字节偏移）；
- 自实现 PNG 反滤波与 APNG 合成（主路径 SOURCE/NONE 精确覆盖，兼容 OVER/dispose）；
- 换帧 + 全帧无损重编码，帧数/时长/循环保留，目标帧等于替换图、其余帧合成像素不变；
- JSON API、CLI（`inspect`/`replace`）、Dockerfile、docker-compose.yml、健康检查；
- 局部帧依赖前帧主样例、尾部 CRC/截断样例，以及越界/错格式/错尺寸附加样例与生成脚本；
- 可重复的回读校验脚本与 HTTP 自检脚本。

**已验证**（见上节与 `tests/`）

- 正常 HTTP 全流程、下载、页面字节数、两种帧号基址；
- 成片用本工具与 Pillow 双解码器回读，像素不变量全部成立；
- 全部要求的损坏类别与附加非法输入均返回带文件名和字节位置的错误，且不产生下载任务。

**未完成 / 环境限制**

- 交付沙箱内没有 Docker 守护进程/CLI，未能在沙箱内实际执行
  `docker compose up --build`；Compose/Dockerfile 按标准 python:3.12-slim
  编写，应用代码仅依赖 Flask 与标准库，已用等价的本机 Python + Flask 运行实测。
  在具备 Docker 的环境执行 `docker compose up --build` 即可复现全部 HTTP 自检。
- 未做身份认证/多用户配额与任务定期清理（任务文件按 job_id 存于卷中，
  仅持有 32 位 hex job_id 者可下载）；如部署到公网需自行加网关/鉴权与清理策略。
