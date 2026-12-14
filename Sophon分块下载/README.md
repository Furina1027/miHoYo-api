# Sophon 分块下载与增量更新

米哈游 PC 启动器（HYP）的下载协议：内容寻址分块（chunk）、zstd 压缩、MD5 校验和跨版本 HDiff 增量补丁。

## 目录

| 文件 | 用途 |
|---|---|
| `Manifest.py` | 下载并解析 depot manifest，生成 `plan.json` |
| `chunkdownloaded.py` | 按计划下载 chunk 并组装文件 |
| `chunkdownloaded2.py` | 只下载 chunk，不组装 |
| `update.py` | 应用 LDiff 增量补丁，导出变更集 |
| `sophon_core.py` | 共用逻辑：会话、路径消毒、chunk 校验与缓存 |
| `Sophon.proto` | depot manifest 定义 |
| `Sophon_ldiff.proto` | 增量补丁清单定义 |

## 环境准备

```bash
pip install -r requirements.txt
protoc --python_out=. Sophon.proto
protoc --python_out=. Sophon_ldiff.proto
```

要求 Python 3.10+，protoc 与 protobuf 运行时大版本一致。生成物已被 `.gitignore` 忽略。

## 整体流程

1. `getGameBranches` 取 `package_id`、`password`、`tag`
2. `getBuild` / `getPatchBuild` 取清单地址：`manifest_download.url_prefix + "/" + manifest.id`
3. 下载清单：zstd 解压 → protobuf 解析
4. 按清单下载 chunk，按 `offset` 拼装，校验 MD5

## 对象与 URL

三种资源对象共用 id 形态 `<16位hex>_<32位hex>`，后半段是对象 MD5。

| 对象 | id | URL |
|---|---|---|
| depot manifest | `manifest_<16hex>_<32hex>` | `manifest_download.url_prefix + "/" + id + url_suffix` |
| chunk | `<16hex>_<32hex>` | `chunk_download.url_prefix + "/" + id + url_suffix` |
| 补丁 | `PatchInfo.id` | `diff_download.url_prefix + "/" + id + url_suffix` |

URL 里的路径段不一定等于响应中的 `build_id` / `patch_id`，拼 URL 时一律使用响应给出的 `url_prefix`。

## 1. 取 application manifest

启动器 API：

```
https://hyp-api.mihoyo.com/hyp/hyp-connect/api/getGameBranches
https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches
```

下载器 API：

```
https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getBuild
https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getPatchBuild
https://sg-downloader-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild
https://sg-downloader-api.hoyoverse.com/downloader/sophon_chunk/api/getPatchBuild
```

beta 环境：`api-beta.mihoyo.com` / `sg-beta-api.hoyoverse.com`（启动器 API 为 `hyp-api-beta.mihoyo.com` / `sg-hyp-api-beta.hoyoverse.com`）。

`getBuild`（GET）参数：`branch`（`main` / `predownload`）、`package_id`、`password`，可选 `tag`、`plat_app`。预下载分支用 `getGameBranches` 返回的 `pre_download` 里的 `package_id` 和 `password`（与 `main` 不同）。

`getPatchBuild`（POST）参数：`branch`、`package_id`、`password`，可选 `plat_app`。请求体必须是 JSON：

```bash
curl -X POST 'https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getPatchBuild' \
  -H 'Content-Type: application/json' \
  -d '{"branch":"predownload","package_id":"...","password":"..."}'
```

返回结构：

- `getBuild`：`data{build_id, tag, manifests[]}`
- `getPatchBuild`：`data{build_id, patch_id, tag, manifests[]}`

`manifests[]` 每项包含 `category_id`、`category_name`、`matching_field`、`manifest{id,checksum,compressed_size,uncompressed_size}`、`chunk_download` 或 `diff_download`、`manifest_download`、`stats`（`getBuild` 另有 `deduplicated_stats`）。完整字段见 [../launcher/launcher.md](../launcher/launcher.md)。

`matching_field` 用于选资源：`game` 是主资源，语音包按 `zh-cn` / `en-us` / `ja-jp` / `ko-kr` 匹配，数字型 field 对应分包。

## 2. 生成下载计划

```bash
python Manifest.py "<manifest_download.url_prefix>/<manifest.id>" \
    [--out plan.json] [--chunk-prefix ...] [--url-suffix ...] [--manifest-md5 <checksum>]
```

`--manifest-md5` 传入 `getBuild` 的 `manifest.checksum`，用于校验清单完整性。

输出 `plan.json`：

```json
{"meta": {"manifest_url": "...", "chunk_prefix": "...", "url_suffix": "", "manifest_md5": "...",
          "file_count": 0, "chunk_refs": 0, "unique_chunks": 0, "planned_bytes": 0},
 "files": [{"file": "...", "is_folder": false, "size": 0, "md5": "...",
            "chunks": [{"chunk_id": "...", "offset": 0}]}],
 "chunks": [{"chunk_id": "...", "compressed_size": 0, "compressed_md5": "...",
             "uncompressed_size": 0, "uncompressed_md5": "..."}]}
```

`files` 只存块引用，块的大小与 MD5 在 `chunks` 里只存一份。

不指定 `--chunk-prefix` 时从 manifest URL 推导（`/manifests/` → `/chunks/`）；推导结果与 `getBuild` 的 `chunk_download.url_prefix` 不一致时显式传入。

## 3. 下载并组装

```bash
python chunkdownloaded.py plan.json [output_dir] [max_workers] \
    [--only 子串] [--limit N] [--max-bytes B] [--cache DIR] [--chunk-prefix ...]
```

- 按唯一块并发下载，再按文件拼装；同一块只下一次
- 块缓存在 `<output_dir>/.sophon_cache/chunks/`，重跑自动跳过，长度不符自动重下
- 校验顺序：`compressed_md5` → `uncompressed_md5` → 整文件 `md5`
- 写入 `<目标>.part` 后原子改名
- `--max-bytes` 超预算时在下载前中止
- 有失败时退出码非 0

只下载块：

```bash
python chunkdownloaded2.py plan.json [chunks_dir] [max_workers] \
    [--only 子串] [--max-bytes B] [--chunk-prefix ...]
```

CDN 支持 HTTP Range（`bytes=N-` 续传）。chunk 响应体是无内容大小的 zstd 帧，必须用 `stream_reader` 流式解压。

## 清单结构

`Sophon.proto`：

```
SophonChunkManifest { repeated SophonChunkFile chunks = 1; }
SophonChunkFile { string file = 1; repeated SophonChunk chunks = 2;
                  bool is_folder = 3; int64 size = 4; string md5 = 5; }
SophonChunk { string id = 1; string uncompressed_md5 = 2; int64 offset = 3;
              int64 compressed_size = 4; int64 uncompressed_size = 5;
              int64 unknown = 6; string compressed_md5 = 7; }
```

- `file` 是相对路径，`md5` 是整文件 MD5
- `offset` 是块在文件内的明文偏移
- `id` 后半段等于 `uncompressed_md5`
- `unknown` 语义未知
- proto3 默认值不上 wire：`offset=0`、`is_folder=false`、`unknown=0` 时字段缺席

## 增量更新（LDiff）

`getBuild?branch=predownload` 返回下个版本的完整包，增量包用 `getPatchBuild`。

1. `POST getPatchBuild`（JSON），取 `manifest_download.url_prefix + "/" + manifest.id`，zstd 解压并校验 `checksum`
2. 按本地版本选择基线 `tag`，读 `FileData.patches[tag]`
3. 有补丁的文件：
   - 校验本地文件 MD5 == `original_file_hash`
   - `Range: bytes={bundle_offset}-{bundle_offset+patch_length-1}`，从 `diff_download.url_prefix + "/" + PatchInfo.id` 取子补丁
   - 打补丁：`hpatchz -f old.bin sub.hdiff new.bin`
   - 校验结果 MD5 == `file_hash`
4. 无补丁的文件走普通 chunk 全量下载
5. 按 `delete_files[tag].files` 删除旧文件

补丁清单结构：

```
LDiffManifest { repeated FileData files = 1; map<string, DeleteFiles> delete_files = 2; }
FileData { string file_name = 1; int64 size = 2; string file_hash = 3;
           map<string, PatchInfo> patches = 4; }
PatchInfo { string id = 1; string tag = 2; string build_id = 3; int64 bundle_size = 4;
            string patches_file_hash = 5; int64 bundle_offset = 6; int64 patch_length = 7;
            string original_file_name = 8; int64 original_file_size = 9;
            string original_file_hash = 10; }
DeleteFiles { repeated FileInfo files = 1; }
FileInfo { string name = 1; int64 size = 2; string hash = 3; }
```

- 一个补丁对象包含多个文件的子补丁，按 `bundle_offset` 首尾相接；同一（对象, tag）下 `sum(patch_length) == bundle_size`
- `patches_file_hash` 是整对象 MD5，只有整对象下载时才能用它校验；切片校验长度和 `HDIFF13` 头即可
- 补丁对象不压缩（`diff_download.compression=0`），清单是 zstd（`manifest_download.compression=1`）
- 基线文件重新下载时，chunk 前缀用基线版本 `getBuild` 的 `chunk_download.url_prefix`，不要用 `PatchInfo.build_id`
- `stats` 以基线 tag 为键；为空 `{}` 表示该分块仅全新安装需要

## 4. 应用增量补丁

`update.py` 按上面的流程生成本地版本的变更集（只读游戏目录）：

```bash
python update.py --game-dir "<游戏目录>" --server bilibili \
    [--out update_out] [--include game] [--only 子串] [--limit N] \
    [--local-version 7.2.0] [--tag 7.3.0] [--ldiff-dir DIR] [--no-ldiff] \
    [--hpatchz path] [--workers 8] [--dry-run]
```

- `--server`：`official` / `bilibili` / `global`，也可用 `--launcher-id`、`--game-id` 覆盖
- 本地版本读 `<游戏目录>/config.ini` 最后一段 `game_version`，可用 `--local-version` 覆盖
- 目标版本默认取 `pre_download`，`--tag` 可指向历史版本
- 补丁切片优先读 `<游戏目录>/ldiff/<PatchInfo.id>`，缺失或不完整时改用 CDN Range；`--no-ldiff` 强制走 CDN
- `--hpatchz` 指定 HDiffPatch 的 `hpatchz.exe`（不在 PATH 时必须给）
- `--dry-run` 只列计划，不写文件

产物：

```
update_out/
├── files/            修改 + 新增后的完整文件（保持游戏内相对路径）
├── delete_files.json 目标版本要删除的文件
└── manifest.json     逐文件明细与执行结果
```

`files/` 是变更集，不是完整客户端：未变文件不复制。还原方式二选一：

- **副本还原（推荐）**：把游戏目录复制到别处，用 `files/` 按相同相对路径覆盖副本，按 `delete_files.json` 删除文件，最后把副本 `config.ini` 的 `game_version` 改成目标版本。
- **原地升级**：先备份游戏目录，再用 `files/` 覆盖游戏目录，按 `delete_files.json` 删除，最后改 `config.ini` 的 `game_version`。补丁清单不包含 `config.ini`，不改版本号启动器会认为版本不符。

## 常见问题

- 大小、数量类 JSON 字段是字符串；`encryption` / `compression` 是数字
- zstd 帧头可能没有内容大小，必须用 `stream_reader`
- 大文件不要整份读入内存，按 offset 写盘
- manifest 里的 `file` 来自服务端，落盘前必须消毒（`sophon_core.safe_join`）
- 请求带 `Accept-Encoding: identity`，避免中间盒压缩导致校验失败
- 加密按 depot 开关，`encryption` + `password`
- `getPatchBuild` 用 JSON 请求体，form 编码会返回 `-502`
- 预下载的 `password` 与 `main` 分支不同

## 已知限制

- 加密 depot（`encryption=1`）的 `password` 解密算法未知
- `SophonChunk` 6 号字段 `unknown` 语义未知

## 许可

MIT，见仓库根目录 [LICENSE](../LICENSE)。
