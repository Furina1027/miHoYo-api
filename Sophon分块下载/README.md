# Sophon 分块下载与跨版本增量更新

米哈游 PC 启动器（HYP）用的下载库 `sophon.dll` 走的是**内容寻址分块（chunk）+ zstd + 双层 MD5 校验 + 跨版本 HDIFF 增量补丁**。本文档描述协议、给出可直接跑的工具，并标注每一条结论的来源与可信度。

协议里的关键路径（chunk URL、Range、zstd、双 MD5、offset 拼装、去重、chunk 前缀推导规则）都已用原神 7.1.0 depot 10017 做过真实下载验证，累计传输约 26 MB。

## 环境准备

```bash
pip install -r requirements.txt          # requests / zstandard / protobuf
protoc --python_out=. Sophon.proto       # 全量 chunk 清单
protoc --python_out=. Sophon_ldiff.proto # 增量补丁清单（两个生成物都被 .gitignore 忽略，需自行生成）
```

要求 Python 3.10+、protoc 与 protobuf 运行时大版本匹配。Microsoft Store 装的 Python 可能受限，建议用官方安装包。

## 一、整体结构

```
启动器 API                     Sophon 库                          CDN
getGameBranches  ─┐
getBuild         ─┴─► application manifest（JSON）
                          │  manifests[] 每个 category 一组：
                          │    manifest{id,checksum,compressed_size,uncompressed_size}
                          │    manifest_download{url_prefix,url_suffix,compression,encryption,password}
                          │    chunk_download   {url_prefix,url_suffix,...}
                          │    diff_download    {url_prefix,url_suffix,...}   ← 增量补丁用
                          ▼
                     depot manifest（protobuf + zstd）  ──►  逐文件 chunk 清单
                          ▼                                        ▼
              全新文件：按 offset 拼接 chunk          老文件：下载 HDIFF 补丁 → 就地更新
                                                     删除清单：按 name+hash 删除
```

三种资源对象共用一套 id 形态：`<16位hex>_<32位hex>`，后半段就是该对象**解压后的 MD5**。

| 对象 | id 形态 | URL |
|---|---|---|
| depot manifest | `manifest_<16hex>_<32hex>` | `manifest_download.url_prefix + "/" + id + url_suffix` |
| chunk | `<16hex>_<32hex>` | `chunk_download.url_prefix + "/" + id + url_suffix` |
| 补丁 | `<16hex>_<32hex>`（`PatchInfo.id`） | `diff_download.url_prefix + "/" + id + url_suffix` |

## 二、逐 chunk 下载与拼装（已实测）

### 1. 拿到 application manifest

需要先有 `package_id`、`branch`、`tag`（版本）以及可选的 `password`，来自 `getGameBranches` / `getBuild`：

```
https://downloader-api.mihoyo.com/downloader/sophon/api/getParamsConfig
https://downloader-api.mihoyo.com/downloader/sophon/api/getABTest
https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getBuild
https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getBuildWithStokenLogin
https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getPatchBuild
```

全球服换成 `https://sg-downloader-api.hoyoverse.com`，另有 beta/dev/testing 三套同名端点。
`sophon.dll` 里 `getBuild` 的实现簇出现的参数名是 `plat_app / package_id / branch / password / token`，请求头有 `x-rpc-device_id` 与 `Cookie`；**但到底是 query string 还是 JSON body 尚未确证**，本文不提供未验证的调用代码。

> 不想碰 API 也能拿到素材：启动器本地就有这些数据的落库副本，见"六、离线取证"。

`getBuild` 响应样例（节选，注意**数值都以字符串下发**）：

```json
{
  "retcode": 0,
  "message": "OK",
  "data": {
    "build_id": "fRVqBXREJxgT",
    "tag": "6.0.0",
    "manifests": [
      {
        "category_id": "10017",
        "category_name": "游戏资源-外网",
        "manifest": {
          "id": "manifest_447a8efc62cc9c01_5b94c65f18a898c898ac1d015e141423",
          "checksum": "5b94c65f18a898c898ac1d015e141423",
          "compressed_size": "6291414",
          "uncompressed_size": "11759785"
        },
        "chunk_download": {
          "encryption": 0, "password": "", "compression": 1,
          "url_prefix": "https://autopatchcn.yuanshen.com/client_app/sophon/chunks/cxgf44wie1a8/keNBn8xtnZIG",
          "url_suffix": ""
        },
        "manifest_download": {
          "encryption": 0, "password": "", "compression": 1,
          "url_prefix": "https://autopatchcn.yuanshen.com/client_app/sophon/manifests/cxgf44wie1a8/keNBn8xtnZIG",
          "url_suffix": ""
        },
        "matching_field": "game",
        "stats":              { "compressed_size": "89392824348", "uncompressed_size": "91705439345", "file_count": "2298", "chunk_count": "79218" },
        "deduplicated_stats": { "compressed_size": "89294554661", "uncompressed_size": "91572064024", "file_count": "2298", "chunk_count": "79107" }
      }
    ]
  }
}
```

`stats` 是"所有文件各自的 chunk 总数"，`deduplicated_stats` 是"去重后的唯一 chunk 数"，两者之差就是被多个文件共享的块数。原神 7.1.0 depot 10017：113,607 引用 → 113,439 唯一块，省 168 次传输、约 134,917,362 B。**跨文件、跨版本复用同一块是这套协议的核心。**

`matching_field` 用于选资源包：`game` 是主资源，语音包按 `zh-cn/en-us/ja-jp/ko-kr` 匹配，另有一批数字型 field（`10100`、`300001`、`400014` 等）对应分包。

### 2. 生成下载计划

```bash
python Manifest.py "<manifest_download.url_prefix>/<manifest.id>" [--out plan.json] [--chunk-prefix ...] [--url-suffix ...]
```

输出 `plan.json`（规范化两张表，块的大小与 MD5 只存一份）：

```json
{"meta":{"manifest_url":"...","chunk_prefix":"...","url_suffix":"","manifest_md5":"...",
         "file_count":2744,"chunk_refs":113607,"unique_chunks":113439,"planned_bytes":128173663540},
 "files":[{"file":"HoYoKProtect.sys","is_folder":false,"size":4513984,"md5":"...",
           "chunks":[{"chunk_id":"a46b..._92fb...","offset":0}]}],
 "chunks":[{"chunk_id":"...","compressed_size":21,"compressed_md5":"...",
            "uncompressed_size":8,"uncompressed_md5":"..."}]}
```

不指定 `--chunk-prefix` 时按观测到的 CDN 规则从 manifest URL 推导（`/manifests/` → `/chunks/`），实测对原神、崩坏 3（`/ptpublic/rel/chunk/`）、绝区零（`/pclauncher/`）三种路径风格都成立，且与 application manifest 里的权威 `chunk_download.url_prefix` 逐字一致。

### 3. 下载并组装

```bash
python chunkdownloaded.py plan.json [output_dir] [max_workers] \
    [--only 子串] [--limit N] [--max-bytes B] [--cache DIR] [--chunk-prefix ...]
```

- 先按**唯一块**并发下载，再按文件拼装，同一块只下一次
- 块以内容 id 命名缓存在 `<output_dir>/.sophon_cache/chunks/`，重跑自动跳过；命中时按 `uncompressed_size` 自检，坏条目自动重下
- 双层校验：`compressed_md5` 验传输，`uncompressed_md5` 验解压，最后整文件 `md5`
- 写 `<目标>.part` 后原子改名，不会留半成品冒充成品；已存在且 MD5 匹配的文件直接跳过
- `--max-bytes` 是预算闸门：计划传输量超限就在**下载之前**中止
- 有失败时退出码非 0

只想要块、不组装：

```bash
python chunkdownloaded2.py plan.json [chunks_dir] [max_workers] [--only 子串] [--max-bytes B]
```

### 4. CDN 行为（实测）

```
GET .../chunks/.../a46b37c17eab4ef0_92fb5d3294f5477f5a82fc760eb8262f
→ 200  Content-Length: 21   Accept-Ranges: bytes
       Content-Type: application/octet-stream;charset=UTF-8
       ETag: "FqtqEAvKn5bOSHWXbRHxwcxoLf2W"

Range: bytes=0-9    → 206  Content-Range: bytes 0-9/21
Range: bytes=5-     → 206  Content-Range: bytes 5-20/21
```

`sophon.dll` 里同时存在 `bytes=%lld-%lld` 和 `bytes=%lld-` 两条格式串，与上面的闭/开区间一一对应，断点续传走的是标准 HTTP Range。响应体是 zstd 帧，**帧头没有内容大小字段，必须流式解压**（`ZstdDecompressor().decompress()` 会抛异常，要用 `stream_reader`）。

## 三、chunk 清单的数据结构

`Sophon.proto` 里的字段号已由实测确认，**字段名只有一部分是权威命名**：

| 消息 | 字段号 | 二进制里的权威名 | 本仓库 proto 命名 | 可信度 |
|---|---|---|---|---|
| `Manifest` | 1 | `sophon_chunk.v1.Manifest` | `chunks` | 名：本仓库自取 |
| `FileData` | 1 | `FileData.file_name` | `file` | ✅ 权威 |
| `FileData` | 2 | — | `chunks` | 名：推断 |
| `FileData` | 3 | — | `is_folder` | 名：推断（实测样本里全部缺席=proto3 默认 false） |
| `FileData` | 4 | — | `size` | 名：推断，语义已由 `sum(uncompressed_size)==size` 证实 |
| `FileData` | 5 | `FileData.file_hash` | `md5` | ✅ 权威，且已证等于整文件 MD5 |
| `ChunkData` | 1 | `ChunkData.id` | `id` | ✅ 权威 |
| `ChunkData` | 2 | `ChunkData.checksum` | `uncompressed_md5` | ✅ 权威（值为块自身明文 MD5，且等于 `id` 后半段） |
| `ChunkData` | 3 | — | `offset` | 名：推断，语义已证实（文件内明文偏移） |
| `ChunkData` | 4/5 | — | `compressed_size` / `uncompressed_size` | 名：推断，语义已证实 |
| `ChunkData` | 6 | — | `unknown` | **语义未知**：113,607 个块里有 110,751 个不同取值、829 个为 0，像 64 位哈希；注意按 int64 还是 uint64 读会差一个符号 |
| `ChunkData` | 7 | — | `compressed_md5` | 名：推断，语义已证实（压缩体 MD5） |

结构不变量（对 2744 个文件全量核验，无一例外）：

- `sum(chunk.uncompressed_size) == file.size`
- 同一文件内 chunk 按 `offset` 首尾相接，无重叠、无空隙
- 不存在 `compressed_size == 0` 的稀疏块
- 一个块可被多个文件引用（内容去重），此时各文件里的 `offset` 不同而 4/5/7 号字段相同

## 四、跨版本增量更新（LDiff）

更新时**不是**把所有 chunk 重下一遍。库里有一条独立的 ldiff 通道，导出函数 `Sophon_StartLDiffTask / CancelLDiffTask / SetLDiffTaskCallback`，源码模块 `sophon\chunk\ldiff\*`、`universal_patches_job.cc`。

### 补丁清单的 schema（字段号与语义均已实测，权威命名来自 `sophon.dll` 内嵌符号）

见 `Sophon_ldiff.proto`（可直接 `protoc --python_out=.`，生成的 map 入口类名 `FileData.PatchesEntry`、`LDiffManifest.DeleteFilesEntry` 与二进制符号同名，可反向确认这两个字段确实是 map）：

```
LDiffManifest
  1  repeated FileData files            // 目标版本该 depot 的全部文件（10017 为 2744 条）
  2  map<string,DeleteFiles> delete_files   // 键=基线 tag

FileData
  1  string file_name      [权威]       // 新文件相对路径
  2  int64    size                      // 新文件明文大小
  3  string file_hash      [权威]       // 新文件 MD5，打完补丁校验它
  4  map<string,PatchInfo> patches      // 键=基线 tag；没有此字段的条目=该文件走 chunk 全量下载

PatchInfo
  1  id                   [权威]        // 补丁对象 id：<16hex>_<32hex>
  2  tag                  [权威]        // 基线 tag
  3  build_id             [权威]        // 基线 build_id → 用来拼基线文件的 chunk 前缀
  4  bundle_size          [实测]        // 补丁对象整体长度，已证 == CDN 的 Content-Range total
  5  patches_file_hash    [权威]        // 补丁对象 MD5，等于 id 下划线后半段
  6  bundle_offset        [实测]        // 本文件子补丁在补丁对象内的字节偏移（为 0 时字段缺席）
  7  patch_length         [实测]        // 本文件子补丁长度
  8  original_file_name   [权威]        // 基线路径（实测与新路径相同）
  9  original_file_size   [实测]        // 基线明文大小
 10  original_file_hash   [权威]        // 基线 MD5，本地文件必须匹配才允许打补丁

DeleteFiles.FileInfo { 1:name[权威], 2:size, 3:hash[权威] }
```

### 补丁对象的内部结构（重要且反直觉）

一个 `PatchInfo.id` 指向的**不是单个文件的补丁，而是多个文件的子补丁顺序拼接**：

- 原神 7.0.0→7.1.0 depot 10017：2,581 个 PatchInfo 只对应 **233 个补丁对象**，单对象 40 MB ~ 420 MB，每个覆盖 1~33 个文件
- 同一对象内各条目按 `bundle_offset` 严格首尾相接，且 `sum(patch_length) == bundle_size` —— **243/243 个 (对象, tag) 组合全部自洽，零反例**
- 每个切片自己就以 `HDIFF13` 开头 → 是彼此独立的 HDiff 流，不是单一 composable 大流

**由此得到一个真实优化**：客户端不必下载整个几百 MB 的补丁对象，只要按 `bytes=bundle_offset..bundle_offset+patch_length-1` 切出自己需要的那个文件的子补丁即可。实测用 Range 从 53,017,662 字节的对象里切出 **29 字节**，切片头就是 `HDIFF13&\x00\x08\x08...`。

### 更新流程

1. `POST getPatchBuild`，参数 `{branch, package_id, password, tag?}`（`tag` 可省略，默认当前版本；取历史版本时 `branch` 需为 `main`）
   响应 `data{build_id, patch_id, tag, manifests[]}`，每个 manifest 条目带 **`diff_download`** 与 `manifest_download`：

   ```
   patch_id        = 3RoSua5Y7N1v
   diff_download.url_prefix     = .../sophon/diffs/cxgf44wie1a8/3RoSua5Y7N1v/10017
   manifest_download.url_prefix = .../sophon/manifests/cxgf44wie1a8/3RoSua5Y7N1v
   diff_download.compression     = 0     ← 补丁对象不压缩（裸 HDIFF13）
   manifest_download.compression = 1     ← 清单是 zstd
   stats = { "7.0.0": {...}, "6.7.0": {...} }   ← 以基线 tag 为键
   ```

   CDN 路径分三级 `/sophon/diffs/{package_token}/{patch_id}/{category_id}`，是 chunk/manifest 之外的第三种前缀。
2. 取 `manifest_download.url_prefix + "/" + manifest.id`，zstd 解压，校验 `checksum` → 得到 `LDiffManifest`
3. 按目标基线 tag 过滤 `FileData.patches`：
   - **有 patches** → 校验本地文件 MD5 == `original_file_hash`；取子补丁（Range 切片或整对象），校验 MD5 == `patches_file_hash`；HPatch 打补丁 → 校验结果 == `file_hash`
   - **无 patches**（新增/不可差分文件）→ 走普通 chunk 全量路径，基线无关
   - 基线文件需要重新取时，chunk 前缀里的 build 段用 `PatchInfo.build_id`（实测 `.../chunks/cxgf44wie1a8/K75N8sBHhKJk/...` 对 7.0.0 有效）
4. 产物写 `<目标>_tmp` → flush → rename（符号 `[ldiff] process new file` / `Rename temp file failed` / `_tmp`）
5. `delete_files[基线tag].files` 按 name(+hash) 删除
6. 已是目标版本则跳过（`Skip file since already finished.`）

### 端到端实测（71 字节完成一次真实增量更新）

```
目标  YuanShen_Data/StreamingAssets/AssetBundles/data_revision
      基线 7.0.0：8 B  md5 60b52abd1b3c9cb23580f361cb8e88bd
      目标 7.1.0：8 B  md5 92fb5d3294f5477f5a82fc760eb8262f
补丁  17c181322dcfcd62_d8f0a3d5994c4a0f9ec5932edcfc4b90  整对象 53,017,662 B
      Range: bytes=43718478-43718506 → 206, 29 B, 头部 b'HDIFF13&...'
基线  由 7.0.0 depot manifest 的 chunk 还原 → 8 B，MD5 == original_file_hash ✅
打补丁 hpatchz -f old.bin diff.hdiff out.bin → diffDataType: HDiff, newDataSize: 8
      out.bin MD5 == file_hash ✅✅
```

进度与统计符号：`total_patch_size` / `patch_size_downloaded` / `patch_size_processed` / `patch_size_applied` / `patch_apply_rate` / `total_added_byte` / `bandwidth_byte`，状态机 `Applying → Applied`；遥测事件 `depot_download_start{depot_guid,file_num,patches_num,if_pre_download}` / `depot_download_finish{result,error_file_info,error_ldiff_info}`。

> **注意**：启动器目录里有 `hpatchz.exe`（HDiffPatch v4.6.9，可外部调用，上面的验证就是用它跑的），但 `sophon.dll` 内**没有任何 `hpatchz` 字符串**，只有 `hpatch`/`hpatch_utils`/`Safe_Memcpy` —— 启动器自己是链接 HPatch 库在进程内打补丁，不外起进程。


## 五、坑

- **proto3 默认值不编码**：`offset=0`、`is_folder=false`、`unknown=0` 在 wire 上直接消失。别用"字段缺席"判断数据缺失。
- **6 号字段按 int64 还是 uint64 读会差一个符号**，113,607 个块里约有半数超过 2^63，两边一对不上就以为 schema 错了。
- **数值型 JSON 全是字符串**（`"compressed_size": "6291414"`），别直接当 int 用。
- **zstd 帧头无内容大小**，一次性 `decompress()` 会炸，必须 `stream_reader`。
- **大文件不要整份进内存**，按 offset 定位写盘；原神单文件可达数十 GB。
- **manifest 里的 `file` 来自服务端**，落盘前必须消毒，否则一个被劫持的清单就能用 `../../` 写到任意位置（`sophon_core.safe_join` 已处理并测过三种穿越形态）。
- **`Accept-Encoding: identity`**：中间盒透明压缩会让 `compressed_md5` 校验莫名其妙失败。
- 加密是按 depot 逐条开关的（`encryption` + `password`），同一批里可能既有明文也有加密。

## 六、离线取证（不打 API 也能拿到素材）

启动器自己就把关键数据落在本地，做研究时比请求 API 更省事：

```
%APPDATA%\miHoYo\HYP\1_1\modules\sophon\sophon_db\chunk_manifest.db   depot_manifest 表：manifest id、checksum、
                                                                        compressed/uncompressed_size、url_prefix、
                                                                        encryption、password、compression、md5
                                                       chunk_config.db  config 表：package_id/branch/depot_id、
                                                                        local_version/server_version、matching_field
                                                       chunk.db         depot_file_data 表：已装文件与版本
                                          ..\manifest\<32hex>           depot manifest 明文缓存（文件名即 checksum）
                                          ..\manifest\manifest_..._...  同一份的 zstd 形态
                                          ..\sophon.log                 WARNING 行里打印了完整 application manifest JSON
```

`sophon.log` 里的 `application_manifest_parser.cc(358)` 行直接给出 `chunk_download`/`manifest_download` 的真实 `url_prefix`，是最省事的交叉验证点。注意 `depot_manifest` 表里**只有 `manifest_` 前缀的条目，没有补丁清单** —— 补丁清单是临时取用、不入库。

## 待办

1. 实现 `update` 子命令：读 `LDiffManifest` → 校验基线 → Range 切子补丁 → HPatch 打补丁 → 校验新 hash → 不可差分回退全量。协议已全部实测，剩下的只是工程实现（还需选一个 HPatch 后端：外部 `hpatchz.exe`，或 Python 侧自己实现 HDIFF13 解码）
2. 加密 depot（`encryption=1`）的 `password` 用法：API 层的 `password` 已确认必传（原神 `main` 分支就是非空的），但用于内容解密的算法仍未确定
3. `SophonChunk` 第 6 号字段（`unknown`）语义
4. `stats.chunk_count` 的口径：10018 报 `file_count 177 / chunk_count 8`，而清单里无 patches 的条目是 137 条，三者对不上，含义待定

## 已知未做

`sophon.dll` 的 `getBuild` 请求体（query 还是 JSON）仍未确证 —— 本次是直接调 API 拿到真实响应，参数形态取自本仓库 `../launcher/launcher.md`，响应结构由解析验证；要把这一环也变成纯逆向结论，需要对 `DoFetchBuildInternal` 做反编译。

## 许可

MIT
