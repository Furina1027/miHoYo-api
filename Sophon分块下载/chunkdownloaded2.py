"""只下载 chunks 到缓存目录（去重、不组装文件）。

用法:
    python chunkdownloaded2.py <plan.json> [cache_dir] [max_workers]
        [--only 子串] [--max-bytes B] [--chunk-prefix ...]

plan.json 的 chunks 段已经是去重后的唯一块清单，所以这里不会出现同一块重复下载。
--only 只挑路径含该子串的文件所引用的块。
"""
import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

from sophon_core import get_chunk, make_session, safe_join


def main():
    ap = argparse.ArgumentParser(description="下载 Sophon chunks 到缓存目录")
    ap.add_argument("plan")
    ap.add_argument("cache_dir", nargs="?", default="chunks")
    ap.add_argument("max_workers", nargs="?", type=int, default=10)
    ap.add_argument("--only", default="")
    ap.add_argument("--max-bytes", type=int, default=0)
    ap.add_argument("--chunk-prefix", default="")
    args = ap.parse_args()

    with open(args.plan, "r", encoding="utf-8") as fp:
        plan = json.load(fp)
    if "chunks" not in plan:
        sys.exit("plan.json 格式不对，请用新版 Manifest.py 重新生成")

    prefix = args.chunk_prefix or plan["meta"]["chunk_prefix"]
    suffix = plan["meta"].get("url_suffix", "")

    if args.only:
        keep = {c["chunk_id"] for f in plan["files"] if args.only in f["file"] for c in f["chunks"]}
        todo = [c for c in plan["chunks"] if c["chunk_id"] in keep]
    else:
        todo = plan["chunks"]

    todo = [c for c in todo if not os.path.exists(safe_join(args.cache_dir, c["chunk_id"]))]
    planned = sum(c["compressed_size"] for c in todo)
    print(f"唯一块 {len(todo)} 个，计划传输 {planned:,} B")
    if args.max_bytes and planned > args.max_bytes:
        sys.exit(f"计划传输 {planned:,} B 超过预算 {args.max_bytes:,} B，中止")

    os.makedirs(args.cache_dir, exist_ok=True)
    session = make_session(args.max_workers)
    ok = fail = 0
    with ThreadPoolExecutor(max_workers=args.max_workers) as ex:
        futs = [ex.submit(get_chunk, session, args.cache_dir, prefix, c, suffix) for c in todo]
        for i, fut in enumerate(as_completed(futs), 1):
            good, _ = fut.result()
            ok += good
            fail += (not good)
            if i % 200 == 0 or i == len(futs):
                print(f"进度 [{i}/{len(futs)}] 成功 {ok} 失败 {fail}")

    print(f"\n完成: 成功 {ok} / 失败 {fail}，缓存在 {args.cache_dir}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
