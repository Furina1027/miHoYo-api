"""Sophon 分块下载的共用部分：会话、路径消毒、带校验的 chunk 获取与缓存。

要点（都是实测确认的）:
  - chunk URL = chunk_download.url_prefix + "/" + chunk_id + url_suffix
  - CDN 返回 Accept-Ranges: bytes，闭区间与开区间 Range 都是 206
  - 响应体是 zstd 帧，帧头没有内容大小，必须流式解压
  - 双层校验：compressed_md5 对传输，uncompressed_md5 对解压结果
"""
import hashlib
import io
import os
import tempfile
import time

import requests
from requests.adapters import HTTPAdapter
import zstandard as zstd

CACHE_SUBDIR = os.path.join(".sophon_cache", "chunks")
CHUNK = 1 << 20


def md5_hex(data):
    return hashlib.md5(data).hexdigest()


def make_session(max_workers):
    # 注意：requests.Session 不保证线程安全。这里按「只发 GET + 连接池」的常见用法
    # 在线程间共享；若出现异常，可改为每个工作线程各建一个 Session。
    s = requests.Session()
    # 连接池按并发数开，否则每个请求重做 TLS 握手
    adapter = HTTPAdapter(pool_connections=max_workers, pool_maxsize=max_workers)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    # 中间盒透明压缩会让 compressed_md5 校验莫名其妙失败
    s.headers.update({"User-Agent": "SophonTools/1.0", "Accept-Encoding": "identity"})
    return s


def safe_join(base, *parts):
    """把来自 CDN manifest 的路径限制在 base 内，挡住 ../ 和绝对路径。"""
    root = os.path.realpath(base)
    target = os.path.realpath(os.path.join(root, *parts))
    if target != root and not target.startswith(root + os.sep):
        raise ValueError(f"越界路径: {os.sep.join(parts)}")
    return target


def cache_paths(cache_dir, chunk_id):
    final = safe_join(cache_dir, chunk_id)
    return final, final + ".part"


def _quiet_remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def stream_decompress(blob):
    dctx = zstd.ZstdDecompressor()
    out = bytearray()
    with dctx.stream_reader(io.BytesIO(blob)) as reader:
        while True:
            part = reader.read(CHUNK)
            if not part:
                break
            out += part
    return bytes(out)


def fetch_into(session, url, part_path, expected_bytes, expected_md5, retries=4):
    """下载到 part_path，支持用 Range 接着已经下好的部分继续。"""
    have = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    # 上次留下的 .part 可能已经完整（甚至超长），先处理掉，避免 Range 越界收到 416
    if have and expected_bytes and have >= expected_bytes:
        if have == expected_bytes and (not expected_md5 or md5_of_file(part_path) == expected_md5):
            return True
        _quiet_remove(part_path)
        have = 0

    for attempt in range(1, retries + 1):
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            with session.get(url, headers=headers, timeout=60, stream=True) as r:
                r.raise_for_status()
                mode = "ab" if have and r.status_code == 206 else "wb"
                if mode == "wb":
                    have = 0
                with open(part_path, mode) as fp:
                    for block in r.iter_content(CHUNK):
                        fp.write(block)
                        have += len(block)
        except Exception as e:
            if attempt == retries:
                print(f"  ❌ {url.rsplit('/', 1)[-1][:24]}… 第{attempt}次仍失败: {e}")
                return False
            time.sleep(min(0.5 * 2 ** (attempt - 1), 8))
            continue
        if expected_bytes and have != expected_bytes:
            if attempt == retries:
                print(f"  ❌ 长度不符: 得到 {have}, 期望 {expected_bytes}")
                return False
            # 长度不对说明续传起点不可信，丢掉重下
            _quiet_remove(part_path)
            have = 0
            continue
        if expected_md5 and md5_of_file(part_path) != expected_md5:
            if attempt == retries:
                print(f"  ❌ compressed_md5 不符，判定传输或CDN数据损坏")
                _quiet_remove(part_path)
                return False
            _quiet_remove(part_path)
            have = 0
            continue
        return True
    return False


def md5_of_file(path):
    h = hashlib.md5()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def decompress_file_to(src_blob, dst_path):
    """把 zstd 字节流式解压写盘，返回 (长度, md5)，不把整块读进内存。"""
    dctx = zstd.ZstdDecompressor()
    h = hashlib.md5()
    total = 0
    with open(src_blob, "rb") as fin, dctx.stream_reader(fin) as reader, open(dst_path, "wb") as fout:
        while True:
            part = reader.read(CHUNK)
            if not part:
                break
            h.update(part)
            fout.write(part)
            total += len(part)
    return total, h.hexdigest()


def get_chunk(session, cache_dir, chunk_prefix, info, url_suffix=""):
    """返回 (ok, 明文长度)。成功时缓存里是解压后的明文，文件名为 chunk_id。"""
    cid = info["chunk_id"]
    final, part = cache_paths(cache_dir, cid)
    if os.path.exists(final):
        size = os.path.getsize(final)
        want = info.get("uncompressed_size")
        if not want or size == want:
            return True, size
        _quiet_remove(final)  # 长度不符说明缓存条目坏了，重下

    os.makedirs(cache_dir, exist_ok=True)
    url = f"{chunk_prefix}/{cid}{url_suffix or ''}"
    if not fetch_into(session, url, part, info.get("compressed_size"),
                      (info.get("compressed_md5") or "").lower()):
        return False, 0

    raw_part = part + ".raw"
    try:
        size, digest = decompress_file_to(part, raw_part)
    except Exception as e:
        print(f"  ❌ {cid[:16]}… zstd 解压失败: {e}")
        _quiet_remove(part)
        _quiet_remove(raw_part)
        return False, 0

    if info.get("uncompressed_size") and size != info["uncompressed_size"]:
        print(f"  ❌ {cid[:16]}… 解压长度 {size} != {info['uncompressed_size']}")
    elif (info.get("uncompressed_md5") or "").lower() != digest:
        print(f"  ❌ {cid[:16]}… uncompressed_md5 校验失败 (得到 {digest})")
    else:
        os.replace(raw_part, final)
        _quiet_remove(part)
        return True, size

    _quiet_remove(part); _quiet_remove(raw_part)
    return False, 0


def prepare_cache_dir(root):
    return safe_join(root, CACHE_SUBDIR)
