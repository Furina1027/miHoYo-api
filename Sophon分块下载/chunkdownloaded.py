"""按 plan.json 下载 chunks 并组装成完整文件（带缓存、断点续传、双层校验）。

用法:
    python chunkdownloaded.py <plan.json> [output_dir] [max_workers]
        [--only 子串] [--limit N] [--max-bytes B] [--cache DIR]

chunk 前缀与 url_suffix 默认取自 plan.json 的 meta（Manifest.py 已推导），
可用 --chunk-prefix 覆盖。加密 depot 的 password 不在计划里，需要另行处理。
"""
import argparse
import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import sophon_core
from sophon_core import CHUNK, get_chunk, make_session, md5_of_file, safe_join


def md5_of_slice(path, start, size):
    h = hashlib.md5()
    with open(path, "rb") as fp:
        fp.seek(start)
        remaining = size
        while remaining > 0:
            block = fp.read(min(CHUNK, remaining))
            if not block:
                break
            h.update(block)
            remaining -= len(block)
    return h.hexdigest()


def load_plan(path):
    with open(path, "r", encoding="utf-8") as fp:
        plan = json.load(fp)
    if "files" not in plan or "chunks" not in plan:
        sys.exit("plan.json 格式不对，请用新版 Manifest.py 重新生成（旧 chunk_ids.json 已不兼容）")
    return plan


def select_files(plan, only, limit):
    out = []
    for f in plan["files"]:
        if f.get("is_folder"):
            continue
        if only and only not in f["file"]:
            continue
        out.append(f)
        if limit and len(out) >= limit:
            break
    return out


def assemble(target, file_info):
    """从缓存把 chunk 拼到 target.part，校验整体 md5 后原子替换。"""
    part = target + ".part"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if os.path.exists(target):
        if file_info.get("md5") and md5_of_file(target) == file_info["md5"].lower():
            print("  ✓ 已存在且 md5 匹配，跳过")
            return True
    with open(part, "wb") as fp:
        fp.truncate(file_info["size"])
        for c in file_info["chunks"]:
            src = safe_join(CACHE, c["chunk_id"])
            if not os.path.exists(src):
                print(f"  ❌ 缓存缺失 {c['chunk_id'][:20]}…")
                os.remove(part)
                return False
            fp.seek(c["offset"])
            with open(src, "rb") as cs:
                for block in iter(lambda: cs.read(CHUNK), b""):
                    fp.write(block)
    if file_info.get("md5") and md5_of_file(part) != file_info["md5"].lower():
        print(f"  ❌ 整体 md5 不符: {file_info['file']}")
        if os.path.exists(part):
            os.remove(part)
        return False
    os.replace(part, target)
    print(f"  ✓ {file_info['file']}  {file_info['size']:,} B  ({len(file_info['chunks'])} 块)")
    return True


CACHE = None


def main():
    global CACHE
    ap = argparse.ArgumentParser(description="下载 Sophon chunks 并组装文件")
    ap.add_argument("plan")
    ap.add_argument("output_dir", nargs="?", default="downloaded_files")
    ap.add_argument("max_workers", nargs="?", type=int, default=10)
    ap.add_argument("--only", default="", help="只处理路径含该子串的文件")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少个文件")
    ap.add_argument("--max-bytes", type=int, default=0, help="本次允许传输的压缩字节预算，超出则中止")
    ap.add_argument("--cache", default="", help="chunk 缓存目录，默认 <output_dir>/.sophon_cache/chunks")
    ap.add_argument("--chunk-prefix", default="")
    args = ap.parse_args()

    plan = load_plan(args.plan)
    meta = plan["meta"]
    prefix = args.chunk_prefix or meta["chunk_prefix"]
    suffix = meta.get("url_suffix", "")
    CACHE = args.cache or os.path.join(args.output_dir, sophon_core.CACHE_SUBDIR)
    os.makedirs(CACHE, exist_ok=True)

    files = select_files(plan, args.only, args.limit)
    if not files:
        sys.exit("筛选后没有文件")

    by_id = {c["chunk_id"]: c for c in plan["chunks"]}
    needed = {}
    for f in files:
        for c in f["chunks"]:
            needed.setdefault(c["chunk_id"], by_id[c["chunk_id"]])
    pending = {cid: info for cid, info in needed.items()
               if not os.path.exists(safe_join(CACHE, cid))}
    planned = sum(i["compressed_size"] for i in pending.values())
    print(f"文件 {len(files)} 个，需要唯一块 {len(needed)} 个，"
          f"其中待下载 {len(pending)} 个 / {planned:,} B（缓存命中 {len(needed) - len(pending)}）")
    if args.max_bytes and planned > args.max_bytes:
        sys.exit(f"计划传输 {planned:,} B 超过预算 {args.max_bytes:,} B，中止")

    session = make_session(args.max_workers)
    ok = fail = 0
    with ThreadPoolExecutor(max_workers=args.max_workers) as ex:
        futs = {ex.submit(get_chunk, session, CACHE, prefix, info, suffix): cid
                for cid, info in pending.items()}
        done = 0
        for fut in as_completed(futs):
            good, _ = fut.result()
            ok += good
            fail += (not good)
            done += 1
            if done % 200 == 0 or done == len(futs):
                print(f"  下载进度 [{done}/{len(futs)}] 成功 {ok} 失败 {fail}")
    if fail:
        print(f"❌ {fail} 个块下载失败，这些文件不会组装")

    assembled = bad = 0
    for f in files:
        target = safe_join(args.output_dir, f["file"])
        if any(not os.path.exists(safe_join(CACHE, c["chunk_id"])) for c in f["chunks"]):
            bad += 1
            continue
        if assemble(target, f):
            assembled += 1
        else:
            bad += 1

    print(f"\n完成: 组装成功 {assembled} / 失败或跳过 {bad}   输出 {args.output_dir}")
    sys.exit(1 if (bad or fail) else 0)


if __name__ == "__main__":
    main()
