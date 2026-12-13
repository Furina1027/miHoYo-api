"""下载并解析 Sophon depot manifest（zstd 压缩的 protobuf），生成下载计划。

用法:
    python Manifest.py <manifest_url> [--out plan.json] [--chunk-prefix ...]
                       [--url-suffix ...] [--manifest-md5 ...]

manifest_url = manifest_download.url_prefix + "/" + manifest.id
--manifest-md5 可传入 getBuild 返回的 manifest.checksum，用于校验清单本身是否完整。
chunk 前缀默认按观测到的 CDN 规则从 manifest_url 推导（/manifests/ -> /chunks/），
可用 --chunk-prefix 覆盖；加密 depot 需另外带上 password 时请用 --chunk-prefix 显式指定。

生成的 plan.json 结构（相对旧版 chunk_ids.json 是破坏性变更）:
    {"meta": {...},
     "files":  [{file,is_folder,size,md5,chunks:[{chunk_id,offset}]}],
     "chunks": [{chunk_id,compressed_size,compressed_md5,uncompressed_size,uncompressed_md5}]}
files 里只放引用（id+offset），块的大小和两个 md5 只存一份在 chunks，避免同一份数据写两遍。
"""
import argparse
import json
import os
import sys

import requests

import sophon_core
from sophon_core import stream_decompress

try:
    import Sophon_pb2
except ImportError:
    sys.exit("缺少 Sophon_pb2.py，先执行: protoc --python_out=. Sophon.proto")


def build(manifest_url, out_path, chunk_prefix=None, url_suffix="", expected_md5=None):
    session = sophon_core.make_session(1)
    r = session.get(manifest_url, timeout=60)
    r.raise_for_status()
    raw = stream_decompress(r.content)
    print(f"manifest 压缩 {len(r.content):,} B -> 解压 {len(raw):,} B")

    raw_md5 = sophon_core.md5_hex(raw)
    if expected_md5 and raw_md5.lower() != expected_md5.lower():
        sys.exit(f"manifest MD5 不符: 得到 {raw_md5}, 期望 {expected_md5}")
    elif expected_md5:
        print(f"manifest MD5 校验通过: {raw_md5}")

    mf = Sophon_pb2.SophonChunkManifest()
    mf.ParseFromString(raw)

    files = []
    unique = {}
    refs = 0
    for f in mf.chunks:
        entries = []
        for c in f.chunks:
            refs += 1
            entries.append({"chunk_id": c.id, "offset": c.offset})
            unique.setdefault(c.id, {
                "chunk_id": c.id,
                "compressed_size": c.compressed_size,
                "compressed_md5": c.compressed_md5,
                "uncompressed_size": c.uncompressed_size,
                "uncompressed_md5": c.uncompressed_md5,
            })
        files.append({"file": f.file, "is_folder": f.is_folder, "size": f.size,
                      "md5": f.md5, "chunks": entries})

    derived = chunk_prefix or manifest_url.rsplit("/", 1)[0].replace("/manifests/", "/chunks/")
    if not chunk_prefix:
        print(f"自动推导 chunk 前缀: {derived}")

    total_comp = sum(c["compressed_size"] for c in unique.values())
    print(f"文件 {len(files)} 个 / chunk 引用 {refs} 个 / 去重后唯一块 {len(unique)} 个"
          f"（省下 {refs - len(unique)} 次传输）")
    print(f"计划传输量（唯一块压缩和）: {total_comp:,} B")

    plan = {
        "meta": {
            "manifest_url": manifest_url,
            "chunk_prefix": derived,
            "url_suffix": url_suffix,
            "manifest_md5": raw_md5,
            "file_count": len(files),
            "chunk_refs": refs,
            "unique_chunks": len(unique),
            "planned_bytes": total_comp,
        },
        "files": files,
        "chunks": list(unique.values()),
    }
    with open(out_path, "w", encoding="utf-8") as fp:
        json.dump(plan, fp, ensure_ascii=False, separators=(",", ":"))
    print(f"已写出 {out_path} ({os.path.getsize(out_path):,} B)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="下载并解析 Sophon depot manifest")
    ap.add_argument("manifest_url")
    ap.add_argument("--out", default="plan.json")
    ap.add_argument("--chunk-prefix", default=None)
    ap.add_argument("--url-suffix", default="")
    ap.add_argument("--manifest-md5", default=None,
                    help="期望的 manifest MD5（getBuild 返回的 manifest.checksum），用于校验清单完整性")
    a = ap.parse_args()
    build(a.manifest_url, a.out, a.chunk_prefix, a.url_suffix, a.manifest_md5)
