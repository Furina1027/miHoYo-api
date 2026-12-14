"""应用 LDiff 增量补丁，导出下个版本的变更集（只读游戏目录）。

用法:
    python update.py --game-dir "<游戏目录>" --server bilibili \
        [--out update_out] [--include game] [--only 子串] [--limit N] \
        [--local-version 7.2.0] [--tag 7.3.0] [--ldiff-dir DIR] [--no-ldiff] \
        [--hpatchz path] [--workers 8] [--dry-run]

产物:
    <out>/files/            修改 + 新增后的完整文件，保持游戏内相对路径
    <out>/delete_files.json 目标版本要删除的文件
    <out>/manifest.json     逐文件明细与执行结果

游戏目录只读：所有写入都在 <out> 下。
退出码：0 成功 | 1 有文件失败 | 2 参数/环境/基线错误
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import requests

import sophon_core

try:
    import Sophon_ldiff_pb2
except ImportError:
    sys.exit("缺少 Sophon_ldiff_pb2.py，先执行: protoc --python_out=. Sophon_ldiff.proto")

SERVERS = {
    "official": {
        "name": "国服官服",
        "branches": "https://hyp-api.mihoyo.com/hyp/hyp-connect/api/getGameBranches",
        "patch": "https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getPatchBuild",
        "launcher_id": "jGHBHlcOq1",
        "game_id": "1Z8W5NHUQb",
    },
    "bilibili": {
        "name": "国服 B 服",
        "branches": "https://hyp-api.mihoyo.com/hyp/hyp-connect/api/getGameBranches",
        "patch": "https://downloader-api.mihoyo.com/downloader/sophon_chunk/api/getPatchBuild",
        "launcher_id": "umfgRO5gh5",
        "game_id": "T2S0Gz4Dr2",
    },
    "global": {
        "name": "国际服",
        "branches": "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches",
        "patch": "https://sg-downloader-api.hoyoverse.com/downloader/sophon_chunk/api/getPatchBuild",
        "launcher_id": "VYTpXlbWo8",
        "game_id": "gopR6Cufr3",
    },
}

COPY_BLOCK = 4 << 20


# ---------------------------------------------------------------- 基础工具

def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(COPY_BLOCK), b""):
            h.update(block)
    return h.hexdigest()


def safe_rel(base, rel):
    """限制在 base 内，挡住绝对路径和 ../ 穿越。"""
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        raise ValueError(f"绝对路径: {rel}")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"越界路径: {rel}")
    return sophon_core.safe_join(base, *parts)


def read_local_version(game_dir, override=None):
    """读 config.ini，取最后出现的 game_version。"""
    if override:
        return override.strip()
    path = os.path.join(game_dir, "config.ini")
    if not os.path.isfile(path):
        raise RuntimeError(f"找不到 {path}，请用 --local-version 指定本地版本")
    version = None
    with open(path, "r", encoding="utf-8-sig") as fp:
        for line in fp:
            if line.lower().startswith("game_version") and "=" in line:
                version = line.split("=", 1)[1].strip()
    if not version:
        raise RuntimeError(f"无法从 {path} 读取 game_version")
    return version


def find_hpatchz(explicit):
    if explicit:
        if not os.path.isfile(explicit):
            raise RuntimeError(f"hpatchz 不存在: {explicit}")
        return explicit
    found = shutil.which("hpatchz") or shutil.which("hpatchz.exe")
    if not found:
        raise RuntimeError("找不到 hpatchz，请用 --hpatchz 指定（HDiffPatch 的 hpatchz.exe）")
    return found


# ---------------------------------------------------------------- API

def get_branches(session, host, launcher_id, game_id):
    r = session.get(host, params=[("game_ids[]", game_id), ("launcher_id", launcher_id)],
                    timeout=30)
    r.raise_for_status()
    d = r.json()
    if d.get("retcode") != 0:
        raise RuntimeError(f"getGameBranches 失败: {d.get('message')}")
    for gb in d["data"]["game_branches"]:
        if gb["game"]["id"] == game_id:
            return gb
    raise RuntimeError(f"分支信息里找不到游戏 {game_id}")


def get_patch_build(session, url, payload):
    """getPatchBuild 用 JSON 请求体；个别端点只认 query，失败时回退。"""
    r = session.post(url, json=payload, timeout=30)
    r.raise_for_status()
    d = r.json()
    if d.get("retcode") != 0:
        r2 = session.post(url, params=payload, timeout=30)
        r2.raise_for_status()
        d2 = r2.json()
        if d2.get("retcode") == 0:
            return d2["data"]
        raise RuntimeError(
            f"getPatchBuild 失败: JSON={d.get('message')} / query={d2.get('message')}")
    return d["data"]


def fetch_manifest(session, entry):
    """下载并校验一个 LDiff 清单，返回解析后的 LDiffManifest。"""
    url = entry["manifest_download"]["url_prefix"] + "/" + entry["manifest"]["id"]
    r = session.get(url, timeout=60)
    r.raise_for_status()
    raw = sophon_core.stream_decompress(r.content)
    if hashlib.md5(raw).hexdigest().lower() != entry["manifest"]["checksum"].lower():
        raise RuntimeError(f"清单 MD5 不符: {url}")
    man = Sophon_ldiff_pb2.LDiffManifest()
    man.ParseFromString(raw)
    return man


# ---------------------------------------------------------------- 补丁切片

def read_container(path, offset, length):
    with open(path, "rb") as fp:
        fp.seek(offset)
        data = fp.read(length)
    if len(data) != length:
        raise RuntimeError(f"ldiff 容器不完整: {os.path.basename(path)}")
    return data


def find_container(ldiff_dir, patch_id):
    if not ldiff_dir or not os.path.isdir(ldiff_dir):
        return None
    want = patch_id.lower()
    for name in os.listdir(ldiff_dir):
        if name.lower() == want:
            p = os.path.join(ldiff_dir, name)
            if os.path.isfile(p):
                return p
    return None


def fetch_slice(session, url, offset, length, retries=3):
    headers = {"Range": f"bytes={offset}-{offset + length - 1}",
               "Accept-Encoding": "identity"}
    last = None
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, headers=headers, timeout=60)
            r.raise_for_status()
            data = r.content
            if r.status_code == 200 and len(data) >= offset + length:
                return data[offset:offset + length]
            if len(data) != length:
                raise RuntimeError(f"切片长度 {len(data)} != {length}")
            return data
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"下载补丁切片失败: {url}: {last}")


# ---------------------------------------------------------------- 任务

@dataclass
class Job:
    rel: str
    kind: str                 # patch | new
    patch_id: str
    offset: int
    length: int
    target_size: int
    target_md5: str
    diff_prefix: str
    category: str = ""
    old_rel: str = ""
    old_md5: str = ""
    status: str = "pending"


@dataclass
class Plan:
    jobs: list = field(default_factory=list)
    deletes: list = field(default_factory=list)
    unchanged: int = 0
    files_total: int = 0
    per_category: dict = field(default_factory=dict)


class Applier:
    def __init__(self, plan, args, session, hpatchz, empty_file):
        self.plan = plan
        self.args = args
        self.session = session
        self.hpatchz = hpatchz
        self.empty_file = empty_file
        self.out_files = os.path.join(args.out, "files")
        self.tmp_dir = os.path.join(args.out, ".tmp")
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.lock = threading.Lock()
        self.done = 0
        self.failed = []
        self.skipped = 0

    def read_slice(self, job):
        if not self.args.no_ldiff:
            container = find_container(self.args.ldiff_dir, job.patch_id)
            if container:
                try:
                    return read_container(container, job.offset, job.length)
                except RuntimeError:
                    pass  # 容器不完整就回退到 CDN
        url = job.diff_prefix.rstrip("/") + "/" + job.patch_id
        return fetch_slice(self.session, url, job.offset, job.length)

    def apply_one(self, job):
        try:
            dest = safe_rel(self.out_files, job.rel)
            if (os.path.isfile(dest) and os.path.getsize(dest) == job.target_size
                    and md5_file(dest) == job.target_md5.lower()):
                with self.lock:
                    self.done += 1
                    self.skipped += 1
                    job.status = "skipped"
                return

            data = self.read_slice(job)
            dest_dir = os.path.dirname(dest)
            os.makedirs(dest_dir, exist_ok=True)
            tmp_out = os.path.join(self.tmp_dir, f"{threading.get_ident()}.out")
            tmp_patch = os.path.join(self.tmp_dir, f"{threading.get_ident()}.hdiff")
            try:
                if data[:5] == b"HDIFF":
                    if job.kind == "new" or not job.old_rel:
                        old_path = self.empty_file
                    else:
                        old_path = safe_rel(self.args.game_dir, job.old_rel)
                        if not os.path.isfile(old_path):
                            raise RuntimeError(f"缺少基线文件: {job.old_rel}")
                        if job.old_md5 and md5_file(old_path) != job.old_md5.lower():
                            raise RuntimeError("基线文件 MD5 与补丁不符")
                    with open(tmp_patch, "wb") as fp:
                        fp.write(data)
                    cp = subprocess.run(
                        [self.hpatchz, "-f", old_path, tmp_patch, tmp_out],
                        capture_output=True, text=True, encoding="utf-8", errors="replace")
                    if cp.returncode != 0 or not os.path.isfile(tmp_out):
                        raise RuntimeError(f"hpatchz 失败: {(cp.stdout or cp.stderr or '')[:200]}")
                elif len(data) == job.target_size:
                    with open(tmp_out, "wb") as fp:
                        fp.write(data)
                else:
                    raise RuntimeError(f"未知片段格式，长度 {len(data)}，目标 {job.target_size}")

                if md5_file(tmp_out) != job.target_md5.lower():
                    raise RuntimeError("产物 MD5 不符")
                os.replace(tmp_out, dest)
                with self.lock:
                    self.done += 1
                    job.status = "ok"
            finally:
                for p in (tmp_out, tmp_patch):
                    if os.path.exists(p):
                        os.remove(p)
        except Exception as e:  # noqa: BLE001 单文件失败不中断整批
            with self.lock:
                self.done += 1
                job.status = "failed"
                self.failed.append((job.rel, f"{type(e).__name__}: {e}"))
            print(f"\n  ✘ {job.rel}: {e}")
        with self.lock:
            if self.done % 20 == 0 or self.done == len(self.plan.jobs):
                print(f"  进度 [{self.done}/{len(self.plan.jobs)}] 失败 {len(self.failed)}")

    def run(self):
        if not self.plan.jobs:
            return
        with ThreadPoolExecutor(max_workers=max(1, self.args.workers)) as ex:
            list(ex.map(self.apply_one, self.plan.jobs))


# ---------------------------------------------------------------- 计划

def build_plan(args, session, data, manifests, baseline):
    plan = Plan()
    parsed = []
    for entry in manifests:
        man = fetch_manifest(session, entry)
        parsed.append((entry, man))
        plan.files_total += len(man.files)

    tags = {tag for _, man in parsed for f in man.files for tag in f.patches}
    if tags and baseline not in tags:
        raise RuntimeError(
            f"补丁清单里没有以 {baseline} 为基线的条目（支持：{', '.join(sorted(tags))}）。"
            f" 请核对 --local-version，或改用完整包。")

    for entry, man in parsed:
        mf = entry.get("matching_field", "")
        diff_prefix = entry["diff_download"]["url_prefix"]
        cnt = {"patch": 0, "new": 0, "same": 0}
        for f in man.files:
            pi = f.patches.get(baseline)
            if pi is None:
                cnt["same"] += 1
                continue
            kind = "patch" if pi.original_file_name else "new"
            cnt[kind] += 1
            plan.jobs.append(Job(
                rel=f.file_name, kind=kind, patch_id=pi.id,
                offset=pi.bundle_offset, length=pi.patch_length,
                target_size=f.size, target_md5=f.file_hash.lower(),
                diff_prefix=diff_prefix, category=mf,
                old_rel=pi.original_file_name, old_md5=pi.original_file_hash))
        plan.unchanged += cnt["same"]
        plan.per_category[mf] = {"patch": cnt["patch"], "new": cnt["new"], "same": cnt["same"]}

    if baseline in {t for _, man in parsed for t in man.delete_files}:
        for _, man in parsed:
            for fi in man.delete_files[baseline].files:
                plan.deletes.append({"file": fi.name, "size": fi.size, "hash": fi.hash})

    if args.only:
        plan.jobs = [j for j in plan.jobs if args.only in j.rel]
    if args.limit:
        plan.jobs = plan.jobs[:args.limit]
    if not args.dry_run and not plan.jobs:
        raise RuntimeError("没有需要处理的文件（检查基线版本或 --only）")
    return plan


def write_outputs(args, data, baseline, plan):
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "delete_files.json"), "w", encoding="utf-8") as fp:
        json.dump(plan.deletes, fp, ensure_ascii=False, indent=2)
    payload = {
        "version": {"local": baseline, "target": data["tag"],
                    "package_id": args.package_id, "patch_id": data.get("patch_id", ""),
                    "build_id": data.get("build_id", "")},
        "include": args.include,
        "stats": {"files": plan.files_total, "jobs": len(plan.jobs),
                  "unchanged": plan.unchanged, "delete": len(plan.deletes),
                  "failed": len([j for j in plan.jobs if j.status == "failed"])},
        "categories": plan.per_category,
        "files": [{"file": j.rel, "kind": j.kind, "size": j.target_size, "md5": j.target_md5,
                   "patch": {"id": j.patch_id, "offset": j.offset, "length": j.length},
                   "original": j.old_rel, "category": j.category, "status": j.status}
                  for j in plan.jobs],
    }
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- 入口

def main():
    ap = argparse.ArgumentParser(description="应用 LDiff 增量补丁，导出变更集（只读游戏目录）")
    ap.add_argument("--game-dir", required=True, help="游戏安装目录（只读）")
    ap.add_argument("--server", choices=sorted(SERVERS), default="official")
    ap.add_argument("--launcher-id", default=None)
    ap.add_argument("--game-id", default=None)
    ap.add_argument("-o", "--out", default="update_out", help="输出目录（默认 update_out）")
    ap.add_argument("--include", default="game",
                    help="分类 matching_field，逗号分隔（如 game,zh-cn）")
    ap.add_argument("--only", default="", help="只处理路径含该子串的文件")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--local-version", default=None, help="覆盖 config.ini 的本地版本")
    ap.add_argument("--tag", default=None, help="目标版本（默认取 pre_download）")
    ap.add_argument("--ldiff-dir", default=None, help="ldiff 容器目录（默认 <game-dir>/ldiff）")
    ap.add_argument("--no-ldiff", action="store_true", help="忽略本地容器，改用 CDN Range")
    ap.add_argument("--hpatchz", default=None, help="hpatchz.exe 路径（默认查 PATH）")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不写文件")
    args = ap.parse_args()

    if not os.path.isdir(args.game_dir):
        sys.exit(f"游戏目录不存在: {args.game_dir}")
    args.ldiff_dir = args.ldiff_dir or os.path.join(args.game_dir, "ldiff")
    args.include = tuple(x.strip() for x in args.include.split(",") if x.strip())

    server = SERVERS[args.server]
    launcher_id = args.launcher_id or server["launcher_id"]
    game_id = args.game_id or server["game_id"]

    try:
        baseline = read_local_version(args.game_dir, args.local_version)
        session = sophon_core.make_session(args.workers)
        gb = get_branches(session, server["branches"], launcher_id, game_id)
        main = gb.get("main") or {}
        pre = gb.get("pre_download") or {}

        if args.tag:
            package_id, password = main["package_id"], main["password"]
            data = get_patch_build(session, server["patch"],
                                   {"branch": "main", "package_id": package_id,
                                    "password": password, "tag": args.tag})
        else:
            if not pre:
                raise RuntimeError("当前没有预下载分支；如需历史版本请加 --tag")
            package_id, password = pre["package_id"], pre["password"]
            data = get_patch_build(session, server["patch"],
                                   {"branch": "predownload", "package_id": package_id,
                                    "password": password})
        args.package_id = data.get("package_id") or package_id
    except Exception as e:  # noqa: BLE001
        sys.exit(f"✘ {e}")

    print(f"本地 {baseline} → 目标 {data['tag']}（{server['name']}）")
    print(f"patch_id {data.get('patch_id', '')}  build_id {data.get('build_id', '')}")

    manifests = [m for m in data["manifests"] if m.get("matching_field") in args.include]
    if not manifests:
        avail = sorted({m.get("matching_field", "") for m in data["manifests"]})
        sys.exit(f"没有匹配 --include {','.join(args.include)} 的清单；可用: {', '.join(avail)}")

    try:
        plan = build_plan(args, session, data, manifests, baseline)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"✘ {e}")

    for mf, c in plan.per_category.items():
        print(f"  {mf:<8} 修改 {c['patch']:>5}  新增 {c['new']:>5}  未变 {c['same']:>6}")
    print(f"待处理 {len(plan.jobs)} 个文件，删除 {len(plan.deletes)} 个")

    if args.dry_run:
        print("dry-run：未写入任何文件")
        return 0

    try:
        hpatchz = find_hpatchz(args.hpatchz)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"✘ {e}")

    os.makedirs(args.out, exist_ok=True)
    empty_file = os.path.join(args.out, ".tmp", "empty.bin")
    os.makedirs(os.path.dirname(empty_file), exist_ok=True)
    open(empty_file, "wb").close()

    applier = Applier(plan, args, session, hpatchz, empty_file)
    applier.run()
    write_outputs(args, data, baseline, plan)

    print(f"\n完成：成功 {len(plan.jobs) - len(applier.failed) - applier.skipped}"
          f" | 跳过 {applier.skipped} | 失败 {len(applier.failed)}")
    print(f"产物：{args.out}")
    return 1 if applier.failed else 0


if __name__ == "__main__":
    sys.exit(main())
