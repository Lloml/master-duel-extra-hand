"""Read-only IL2CPP v31/v39 memory reader backed by MD.MemoryHost.exe.

Works identically under native Windows Python and WSL Python (via interop).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .constants import SUPPORTED_LAYOUTS

IS_WINDOWS = sys.platform == "win32"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HELPER_EXE = PROJECT_ROOT / "bin" / "MD.MemoryHost.exe"
LAYOUT_CACHE_PATH = PROJECT_ROOT / "data" / "layout_cache.json"

_SHA256_MEM_CACHE: Dict[Tuple[str, int, int], str] = {}

_ANCHOR_CLASS_NAMES: Tuple[str, ...] = (
    "System.Object",
    "System.String",
    "System.Type",
    "System.Int32",
    "System.ValueType",
    "System.Array",
    "UnityEngine.Object",
    "UnityEngine.GameObject",
)

_IMAGE_SCN_MEM_EXECUTE = 0x20000000
_IMAGE_SCN_MEM_WRITE = 0x80000000
_PTR_SCAN_MIN = 0x100000
_PTR_SCAN_MAX = 0x7FFFFFFFFFFF


def to_local_path(win_path: str) -> str:
    """Convert a Windows path returned by MemoryHost to a local filesystem path."""
    if IS_WINDOWS:
        return win_path
    if len(win_path) >= 2 and win_path[1] == ":":
        return f"/mnt/{win_path[0].lower()}" + win_path[2:].replace("\\", "/")
    return win_path


def _popen_kwargs() -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def find_masterduel_pid(process_name: str = "masterduel.exe") -> Optional[int]:
    """Find running masterduel.exe PID using Windows tasklist (zero dependencies)."""
    cmd = (
        ["tasklist", "/FI", f"IMAGENAME eq {process_name}", "/FO", "CSV", "/NH"]
        if IS_WINDOWS
        else ["tasklist.exe", "/FI", f"IMAGENAME eq {process_name}", "/FO", "CSV", "/NH"]
    )
    cwd = None if IS_WINDOWS else "/mnt/c"
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            cwd=cwd,
            **_popen_kwargs(),
        )
    except Exception:
        return None
    raw = proc.stdout.decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        line = line.strip()
        if not line or process_name.lower() not in line.lower():
            continue
        m = re.match(r'^"[^"]+","(\d+)"', line)
        if m:
            return int(m.group(1))
    return None


class Metadata:
    """IL2CPP global-metadata.dat v31 / v39 parser."""

    def __init__(self, path: str | Path) -> None:
        self.b = Path(path).read_bytes()
        magic, self.version = struct.unpack_from("<Ii", self.b, 0)
        if magic != 0xFAB11BAF or self.version not in (31, 39):
            raise RuntimeError(f"Unsupported IL2CPP metadata magic={hex(magic)} version={self.version}")
        self.strings = self._section(2)
        self.fields = self._section(11)
        self.types = self._section(19)
        if self.version == 39:
            count = lambda i: struct.unpack_from("<I", self.b, 16 + i * 12)[0]
            interfaces = self._section(18)
            n = count(18)
            self.type_width = interfaces[1] // n - 4
            c14 = count(14)
            self.generic_width = 1 if c14 <= 255 else (2 if c14 <= 65535 else 4)
            self.stride = 68 + 3 * self.type_width + self.generic_width
        else:
            self.type_width = 4
            self.generic_width = 4
            self.stride = 88
        self.type_count = self.types[1] // self.stride
        self.field_stride = 8 + self.type_width

    def _section(self, idx: int) -> Tuple[int, int]:
        step = 12 if self.version == 39 else 8
        return struct.unpack_from("<II", self.b, 8 + idx * step)

    def _uint_le(self, pos: int, width: int) -> int:
        return int.from_bytes(self.b[pos : pos + width], "little")

    def string(self, idx: int) -> str:
        start = self.strings[0] + idx
        end = self.b.index(0, start)
        return self.b[start:end].decode("utf-8", errors="replace")

    def get_type(self, idx: int) -> Dict[str, Any]:
        p = self.types[0] + idx * self.stride
        name = self.string(struct.unpack_from("<i", self.b, p)[0])
        ns = self.string(struct.unpack_from("<i", self.b, p + 4)[0])
        full = f"{ns}.{name}" if ns else name
        byval = self._uint_le(p + 8, self.type_width)
        return {"index": idx, "name": name, "ns": ns, "full": full, "byval": byval}


class MemoryTransport:
    """Line-delimited JSON IPC transport to read-only MD.MemoryHost.exe."""

    def __init__(self, pid: int, exe_path: Optional[str | Path] = None) -> None:
        self.pid = pid
        self.exe_path = str(exe_path or DEFAULT_HELPER_EXE)
        if not Path(self.exe_path).exists():
            raise FileNotFoundError(f"MD.MemoryHost.exe not found at {self.exe_path}")
        self.proc = subprocess.Popen(
            [self.exe_path, str(pid)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            **_popen_kwargs(),
        )
        assert self.proc.stdout is not None and self.proc.stdin is not None
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MemoryHost failed to attach PID {pid}: {err.strip()}")
        self.ready = json.loads(line)
        self.req_id = 0
        self.closed = False

    def is_alive(self) -> bool:
        return (not self.closed) and (self.proc.poll() is None)

    def _call(self, payload: Dict[str, Any]) -> Any:
        if self.closed or self.proc.poll() is not None:
            raise RuntimeError("MemoryHost process is not running")
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.req_id += 1
        payload["id"] = self.req_id
        self.proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            self.closed = True
            raise RuntimeError(f"MemoryHost closed unexpectedly: {err.strip()}")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RuntimeError(f"MemoryHost error: {resp.get('error')}")
        return resp["result"]

    def modules(self) -> List[Dict[str, Any]]:
        return self._call({"op": "modules"})

    def read(self, addr: int, length: int) -> bytes:
        return base64.b64decode(
            self._call({"op": "read", "address": str(addr), "length": int(length)})
        )

    def read_many(self, ranges: List[Tuple[int, int]]) -> List[bytes]:
        if not ranges:
            return []
        payload = {
            "op": "readMany",
            "ranges": [{"address": str(a), "length": int(n)} for a, n in ranges],
        }
        items = self._call(payload)
        return [base64.b64decode(b64) for b64 in items]

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=1.5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def _sha256_file_cached(path: str | Path) -> str:
    """Compute SHA-256 of a large binary (e.g. GameAssembly.dll) with streaming + stat cache."""
    p = Path(path)
    st = p.stat()
    key = (str(p.resolve()), int(st.st_size), int(st.st_mtime_ns))
    cached = _SHA256_MEM_CACHE.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(1048576)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    _SHA256_MEM_CACHE[key] = digest
    return digest


def _load_layout_cache(cache_path: Path = LAYOUT_CACHE_PATH) -> Dict[str, Dict[str, Any]]:
    try:
        if not cache_path.exists():
            return {}
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_layout_cache(
    sha256: str,
    rva: int,
    type_count: int,
    metadata_version: int,
    cache_path: Path = LAYOUT_CACHE_PATH,
) -> None:
    try:
        data = _load_layout_cache(cache_path)
        data[sha256] = {
            "rva": int(rva),
            "rva_hex": hex(int(rva)),
            "type_count": int(type_count),
            "metadata_version": int(metadata_version),
            "discovered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cache_path)
    except Exception:
        pass


def _parse_pe_writable_sections(ga_path: str | Path) -> List[Tuple[str, int, int, int]]:
    """Parse PE section headers and return writable non-executable sections as (name, vaddr, vsize, rsize)."""
    with Path(ga_path).open("rb") as fh:
        hdr = fh.read(8192)
    if len(hdr) < 0x40 or hdr[:2] != b"MZ":
        raise RuntimeError("Invalid PE header (missing MZ signature)")
    pe_off = struct.unpack_from("<I", hdr, 0x3C)[0]
    if pe_off + 24 > len(hdr) or hdr[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise RuntimeError("Invalid PE header (missing PE signature)")
    num_sec = struct.unpack_from("<H", hdr, pe_off + 6)[0]
    opt_sz = struct.unpack_from("<H", hdr, pe_off + 20)[0]
    sec_off = pe_off + 24 + opt_sz
    if sec_off + num_sec * 40 > len(hdr):
        with Path(ga_path).open("rb") as fh:
            hdr = fh.read(sec_off + num_sec * 40)

    out: List[Tuple[str, int, int, int]] = []
    for i in range(num_sec):
        o = sec_off + i * 40
        name = hdr[o : o + 8].rstrip(b"\x00").decode("ascii", errors="replace")
        vsize, vaddr, rsize, _rptr = struct.unpack_from("<IIII", hdr, o + 8)
        chars = struct.unpack_from("<I", hdr, o + 36)[0]
        is_write = bool(chars & _IMAGE_SCN_MEM_WRITE)
        is_exec = bool(chars & _IMAGE_SCN_MEM_EXECUTE)
        if is_write and not is_exec and vsize >= 64:
            out.append((name, int(vaddr), int(vsize), int(rsize)))
    # Prefer .data / .bss sections first
    out.sort(key=lambda s: (0 if s[0].lower() in (".data", ".bss") else 1, s[1]))
    return out


def _build_anchor_classes(meta: "Metadata") -> List[Tuple[int, str, str]]:
    """Collect unique (type_index, name, namespace) anchor descriptors from global-metadata.dat."""
    lookup: Dict[str, List[int]] = {}
    for i in range(meta.type_count):
        t = meta.get_type(i)
        full = t["full"]
        if full in _ANCHOR_CLASS_NAMES:
            lookup.setdefault(full, []).append(i)
    anchors: List[Tuple[int, str, str]] = []
    for full in _ANCHOR_CLASS_NAMES:
        ids = lookup.get(full)
        if ids and len(ids) == 1:
            t = meta.get_type(ids[0])
            anchors.append((ids[0], t["name"], t["ns"]))
    return anchors


def _safe_read_many(
    mem: "MemoryTransport", ranges: List[Tuple[int, int]]
) -> List[Optional[bytes]]:
    """Adaptive binary-splitting read_many that tolerates unmapped/guard pages without aborting the batch."""
    if not ranges:
        return []
    out: List[Optional[bytes]] = [None] * len(ranges)

    def _rec(lo: int, hi: int) -> None:
        sub = ranges[lo:hi]
        try:
            res = mem.read_many(sub)
            for idx, blob in enumerate(res):
                out[lo + idx] = blob
        except Exception:
            if hi - lo <= 1:
                out[lo] = None
                return
            mid = (lo + hi) // 2
            _rec(lo, mid)
            _rec(mid, hi)

    for start in range(0, len(ranges), 128):
        _rec(start, min(len(ranges), start + 128))
    return out


def _read_cstr_probe(mem: "MemoryTransport", addr: int) -> Optional[str]:
    if not (_PTR_SCAN_MIN <= addr < _PTR_SCAN_MAX):
        return None
    try:
        # Read safely within current 4KB page boundary to avoid crossing into an unmapped next page
        page_rem = 4096 - (addr & 0xFFF)
        n = min(64, page_rem)
        if n <= 0:
            return None
        b = mem.read(addr, n)
    except Exception:
        return None
    z = b.find(0)
    raw = b[:z] if z >= 0 else b
    return raw.decode("utf-8", errors="replace")


def verify_class_table_ptr(
    mem: "MemoryTransport",
    table_ptr: int,
    anchors: List[Tuple[int, str, str]],
    min_matches: int = 3,
) -> Tuple[bool, int]:
    """Verify whether table_ptr points to IL2CPP's s_TypeInfoDefinitionTable (Il2CppClass**).

    Returns (is_valid, matched_anchor_count). Zero false positives: requires at least `min_matches`
    exact (name, namespace) matches AND zero conflicting non-null class entries.
    """
    if not (_PTR_SCAN_MIN <= table_ptr < _PTR_SCAN_MAX) or (table_ptr & 7) != 0:
        return False, 0
    if not anchors:
        return False, 0

    ranges = [(table_ptr + idx * 8, 8) for idx, _, _ in anchors]
    try:
        blobs = mem.read_many(ranges)
    except Exception:
        return False, 0

    matched = 0
    for (_idx, exp_name, exp_ns), blob in zip(anchors, blobs):
        kp = struct.unpack("<Q", blob)[0]
        if kp == 0:
            continue
        if not (_PTR_SCAN_MIN <= kp < _PTR_SCAN_MAX) or (kp & 7) != 0:
            return False, 0
        try:
            hdr = mem.read(kp + 16, 16)
        except Exception:
            return False, 0
        np, nsp = struct.unpack("<QQ", hdr)
        got_name = _read_cstr_probe(mem, np)
        got_ns = _read_cstr_probe(mem, nsp)
        if got_name != exp_name or got_ns != exp_ns:
            return False, 0
        matched += 1

    need = min(min_matches, len(anchors))
    return matched >= need, matched


def discover_class_table_rva(
    mem: "MemoryTransport",
    ga_base: int,
    ga_size: int,
    ga_path: str | Path,
    meta: "Metadata",
) -> Tuple[int, int, Dict[str, Any]]:
    """Automatically locate IL2CPP s_TypeInfoDefinitionTable RVA in a live GameAssembly.dll.

    Compiler- and version-independent:
    - Pass 1: Scan BSS tails (uninitialized portion of all writable non-exec PE sections).
    - Pass 2: Fallback to initialized portions of all writable non-exec PE sections.
    Verifies candidates against multiple core IL2CPP anchor classes from global-metadata.dat.

    Returns (rva, table_ptr, stats_dict). Raises RuntimeError if not found.
    """
    t0 = time.monotonic()
    anchors = _build_anchor_classes(meta)
    if len(anchors) < 3:
        raise RuntimeError(f"Insufficient anchor classes in global-metadata.dat ({len(anchors)})")

    sections = _parse_pe_writable_sections(ga_path)
    if not sections:
        raise RuntimeError("No writable data sections found in GameAssembly.dll")

    # Build ordered scan segments: Pass 1 = BSS tails (vaddr+rsize .. vaddr+vsize), Pass 2 = initialized data
    bss_segments: List[Tuple[str, int, int]] = []
    init_segments: List[Tuple[str, int, int]] = []
    for sname, vaddr, vsize, rsize in sections:
        init_len = min(vsize, rsize)
        bss_start = vaddr + (init_len & ~7)
        bss_end = vaddr + vsize
        if bss_end - bss_start >= 8:
            bss_segments.append((f"{sname}:bss", bss_start, bss_end))
        if init_len >= 8:
            init_segments.append((f"{sname}:init", vaddr, vaddr + init_len))

    probe_anchors = anchors[:2]  # Primary probes: System.Object, System.String
    total_bytes_scanned = 0
    total_unique_ptrs = 0
    total_stage2 = 0

    def _scan_segments(segments: List[Tuple[str, int, int]], pass_name: str) -> Optional[Tuple[int, int, int, str]]:
        nonlocal total_bytes_scanned, total_unique_ptrs, total_stage2
        for seg_label, seg_start, seg_end in segments:
            buf = bytearray()
            pos = seg_start
            while pos < seg_end:
                chunk = min(524288, seg_end - pos)
                try:
                    buf.extend(mem.read(ga_base + pos, chunk))
                except Exception:
                    # Skip unreadable tail pages if virtual size extends past mapped pages
                    break
                pos += chunk
            total_bytes_scanned += len(buf)
            if len(buf) < 8:
                continue

            # Collect unique 8-byte aligned heap-like pointers outside GameAssembly image
            cands: List[Tuple[int, int]] = []
            seen_vals: set[int] = set()
            for off in range(0, len(buf) - 7, 8):
                val = struct.unpack_from("<Q", buf, off)[0]
                if not (_PTR_SCAN_MIN <= val < _PTR_SCAN_MAX) or (val & 7) != 0:
                    continue
                if ga_size > 0 and ga_base <= val < ga_base + ga_size:
                    continue
                if val in seen_vals:
                    continue
                seen_vals.add(val)
                cands.append((seg_start + off, val))
            total_unique_ptrs += len(cands)
            if not cands:
                continue

            # Fast stage-1 probe using primary anchors (System.Object, then System.String if needed)
            stage2_seen: set[int] = set()
            for probe_idx, _p_name, _p_ns in probe_anchors:
                blobs = _safe_read_many(mem, [(v + probe_idx * 8, 8) for _, v in cands])
                stage2: List[Tuple[int, int]] = []
                for (rva, v), b in zip(cands, blobs):
                    if b is None or v in stage2_seen:
                        continue
                    kp = struct.unpack("<Q", b)[0]
                    if _PTR_SCAN_MIN <= kp < _PTR_SCAN_MAX and (kp & 7) == 0:
                        stage2_seen.add(v)
                        stage2.append((rva, v))
                total_stage2 += len(stage2)
                for rva, v in stage2:
                    ok_v, matched_cnt = verify_class_table_ptr(mem, v, anchors, min_matches=3)
                    if ok_v:
                        return rva, v, matched_cnt, f"{pass_name}:{seg_label}"
        return None

    hit = _scan_segments(bss_segments, "bss") or _scan_segments(init_segments, "init")
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if hit is None:
        raise RuntimeError(
            f"Auto-scan failed to locate IL2CPP class table in GameAssembly.dll "
            f"(scanned {total_bytes_scanned // 1024} KB, {total_unique_ptrs} ptrs, {elapsed_ms} ms)"
        )

    rva, table_ptr, matched_cnt, where = hit
    return rva, table_ptr, {
        "rva": rva,
        "rva_hex": hex(rva),
        "table_ptr": hex(table_ptr),
        "matched_anchors": matched_cnt,
        "total_anchors": len(anchors),
        "segment": where,
        "bytes_scanned": total_bytes_scanned,
        "unique_ptrs": total_unique_ptrs,
        "stage2_checked": total_stage2,
        "elapsed_ms": elapsed_ms,
    }


class OwnedContext:
    """IL2CPP reflection reader over MemoryTransport with per-snapshot caching."""

    def __init__(
        self,
        memory: MemoryTransport,
        base: int,
        rva: int,
        metadata: Metadata,
        game_assembly_sha256: str = "",
        rva_source: str = "builtin",
    ) -> None:
        self.memory = memory
        self.base = base
        self.rva = rva
        self.metadata = metadata
        self.game_assembly_sha256 = game_assembly_sha256
        self.rva_source = rva_source

        # Per-snapshot transient byte cache (cleared before every snapshot)
        self.cache: Dict[Tuple[int, int], bytes] = {}
        self.used: Dict[Tuple[int, int], bytes] = {}
        # Ranges the last full snapshot touched; fetched in batches at the start of the next one
        self.hot: List[Tuple[int, int]] = []

        # Immutable type metadata caches (valid for lifetime of GameAssembly.dll in PID)
        self.fields_cache: Dict[int, List[Dict[str, Any]]] = {}
        self.names_cache: Dict[int, str] = {}
        self.cstr_cache: Dict[int, str] = {}
        self.class_ptr_cache: Dict[str, int] = {}
        self.type_indices: Dict[int, int] = {}
        self.lookup: Dict[str, List[int]] = {}
        for i in range(metadata.type_count):
            t = metadata.get_type(i)
            self.type_indices[t["byval"]] = i
            self.lookup.setdefault(t["full"], []).append(i)

        self.table = struct.unpack("<Q", memory.read(base + rva, 8))[0]
        if self.table < 65536:
            raise RuntimeError(f"IL2CPP class table unavailable at {hex(base + rva)}")

    @classmethod
    def connect(
        cls,
        pid: int,
        exe_path: Optional[str | Path] = None,
        metadata_cache: Optional[Dict[str, Metadata]] = None,
        force_scan: bool = False,
    ) -> Tuple[MemoryTransport, "OwnedContext"]:
        mem = MemoryTransport(pid, exe_path=exe_path)
        try:
            mods = mem.modules()
            md_exe = next((m for m in mods if m["name"].lower() == "masterduel.exe"), None)
            ga = next((m for m in mods if m["name"].lower() == "gameassembly.dll"), None)
            if not md_exe or not ga:
                raise RuntimeError("Master Duel modules (masterduel.exe / GameAssembly.dll) not loaded yet")

            ga_base = int(ga["address"])
            ga_size = int(ga.get("size", 0) or 0)
            ga_path = to_local_path(ga["path"])
            md_dir = os.path.dirname(to_local_path(md_exe["path"]))
            meta_path = os.path.join(
                md_dir, "masterduel_Data", "il2cpp_data", "Metadata", "global-metadata.dat"
            )
            if metadata_cache is not None and meta_path in metadata_cache:
                meta = metadata_cache[meta_path]
            else:
                meta = Metadata(meta_path)
                if metadata_cache is not None:
                    metadata_cache[meta_path] = meta

            sha = _sha256_file_cached(ga_path)
            anchors = _build_anchor_classes(meta)

            def _try_candidate_rva(cand_rva: Optional[int]) -> bool:
                if not isinstance(cand_rva, int) or cand_rva <= 0:
                    return False
                try:
                    tptr = struct.unpack("<Q", mem.read(ga_base + cand_rva, 8))[0]
                except Exception:
                    return False
                ok_v, _ = verify_class_table_ptr(mem, tptr, anchors, min_matches=3)
                return ok_v

            rva: Optional[int] = None
            rva_source = ""

            if not force_scan:
                # L1: Builtin verified SHA-256 layout map
                builtin_rva = SUPPORTED_LAYOUTS.get(sha)
                if builtin_rva is not None and _try_candidate_rva(builtin_rva):
                    rva = builtin_rva
                    rva_source = "builtin"

                # L2: Persistent local auto-discovered cache (data/layout_cache.json)
                if rva is None:
                    cache_entry = _load_layout_cache().get(sha)
                    if isinstance(cache_entry, dict):
                        cached_rva = cache_entry.get("rva")
                        if _try_candidate_rva(cached_rva):
                            rva = int(cached_rva)
                            rva_source = "cache"

            # L3: Automatic runtime PE data-section scan (resilient to game updates!)
            if rva is None:
                found_rva, _tptr, _stats = discover_class_table_rva(
                    mem, ga_base=ga_base, ga_size=ga_size, ga_path=ga_path, meta=meta
                )
                rva = found_rva
                rva_source = "auto_scan"
                _save_layout_cache(
                    sha256=sha,
                    rva=rva,
                    type_count=meta.type_count,
                    metadata_version=meta.version,
                )

            ctx = cls(
                mem,
                ga_base,
                rva,
                meta,
                game_assembly_sha256=sha,
                rva_source=rva_source,
            )
            return mem, ctx
        except Exception:
            mem.close()
            raise

    def begin_snapshot(self) -> None:
        self.cache.clear()
        self.used.clear()

    def prefetch_hot(self) -> None:
        """Batch-read what the previous full snapshot touched (one IPC round trip per 128 ranges)."""
        for key, blob in zip(self.hot, _safe_read_many(self.memory, self.hot)):
            if blob is not None:
                self.cache[key] = blob

    def remember_hot(self) -> None:
        """Record the cache keys behind this snapshot's reads (mirrors the block split in bytes())."""
        keys = set()
        for a, n in self.used:
            block = a & ~63
            if n <= 64 and a - block + n <= 64 and (block % 4096) <= 4032:
                keys.add((block, 64))
            elif n <= 4096:
                keys.add((a, n))
        self.hot = sorted(keys)

    def validate_snapshot(self) -> bool:
        """Verify all ranges read in this snapshot haven't mutated mid-read."""
        entries = list(self.used.items())
        at = 0
        while at < len(entries):
            chunk: List[Tuple[Tuple[int, int], bytes]] = []
            total = 0
            while at < len(entries) and len(chunk) < 128:
                entry = entries[at]
                if total + len(entry[1]) > 1048576:
                    break
                chunk.append(entry)
                total += len(entry[1])
                at += 1
            ranges = [k for k, _ in chunk]
            fresh = self.memory.read_many(ranges)
            for idx, b in enumerate(fresh):
                if b != chunk[idx][1]:
                    return False
        return True

    def bytes(self, a: int, n: int) -> bytes:
        if a < 65536 or n < 1 or n > 1048576:
            raise ValueError(f"Invalid read: {hex(a)} len={n}")
        if n <= 64:
            block = a & ~63
            off = a - block
            if off + n <= 64 and (block % 4096) <= 4032:
                key = (block, 64)
                b = self.cache.get(key)
                if b is None:
                    b = self.memory.read(block, 64)
                    self.cache[key] = b
                val = b[off : off + n]
                self.used[(a, n)] = val
                return val
        key = (a, n)
        b = self.cache.get(key)
        if b is None:
            b = self.memory.read(a, n)
            self.cache[key] = b
        self.used[key] = b
        return b

    def ptr(self, a: int) -> int:
        return struct.unpack("<Q", self.bytes(a, 8))[0]

    def i32(self, a: int) -> int:
        return struct.unpack("<i", self.bytes(a, 4))[0]

    def u32(self, a: int) -> int:
        return struct.unpack("<I", self.bytes(a, 4))[0]

    def u16(self, a: int) -> int:
        return struct.unpack("<H", self.bytes(a, 2))[0]

    def cstring(self, a: int, cached: bool = True) -> str:
        """Read a C string. Pass cached=False for text the game can free: its address gets reused."""
        known = self.cstr_cache.get(a) if cached else None
        if known is not None:
            return known
        chunks: List[bytes] = []
        i = 0
        while i < 4096:
            at = a + i
            length = min(32, 4096 - (at % 4096), 4096 - i)
            b = self.bytes(at, length)
            end = b.find(0)
            if end >= 0:
                chunks.append(b[:end])
                text = b"".join(chunks).decode("utf-8", errors="replace")
                if cached:
                    self.cstr_cache[a] = text
                return text
            chunks.append(b)
            i += length
        raise RuntimeError("CString too long")

    def name(self, k: int) -> str:
        cached = self.names_cache.get(k)
        if cached is not None:
            return cached
        n = self.cstring(self.ptr(k + 16))
        ns = self.cstring(self.ptr(k + 24))
        full = f"{ns}.{n}" if ns else n
        self.names_cache[k] = full
        return full

    def get_class(self, full_name: str) -> "OwnedRef":
        k = self.class_ptr_cache.get(full_name)
        if not k:
            ids = self.lookup.get(full_name)
            if not ids or len(ids) != 1:
                raise RuntimeError(f"Class missing/ambiguous: {full_name}")
            k = self.ptr(self.table + ids[0] * 8)
            if not k:
                raise RuntimeError(f"Class not initialized: {full_name}")
            if self.name(k) != full_name:
                raise RuntimeError(f"Class table identity mismatch for {full_name}")
            self.class_ptr_cache[full_name] = k
        return OwnedRef(self, 0, k, static_only=True)

    def get_fields(self, k: int) -> List[Dict[str, Any]]:
        cached = self.fields_cache.get(k)
        if cached is not None:
            return cached
        count = self.u16(k + 292)
        if count > 4096:
            raise RuntimeError(f"Invalid field count {count}")
        base = self.ptr(k + 128)
        out: List[Dict[str, Any]] = []
        for i in range(count):
            p = base + i * 32
            ftype = self.ptr(p + 8)
            bits = self.u32(ftype + 8)
            out.append(
                {
                    "name": self.cstring(self.ptr(p)),
                    "type": ftype,
                    "offset": self.i32(p + 24),
                    "static": bool(bits & 16),
                }
            )
        self.fields_cache[k] = out
        return out

    def field(self, k: int, name: str) -> Tuple[Dict[str, Any], int]:
        cur = k
        for _ in range(64):
            if not cur:
                break
            for f in self.get_fields(cur):
                if f["name"] == name or f["name"] == f"<{name}>k__BackingField":
                    return f, cur
            cur = self.ptr(cur + 88)
        raise KeyError(f"Field not found: {name} on {self.name(k)}")

    def type_class(self, ftype: int) -> int:
        data = self.ptr(ftype)
        kind = self.bytes(ftype + 10, 1)[0]
        if kind == 21:
            if data < 65536:
                raise RuntimeError("Generic type handle null")
            k = self.ptr(data + 24)
            if not k:
                raise RuntimeError("Generic class uninitialized")
            return k
        if data < 65536:
            raise RuntimeError("Type handle null")
        w = self.metadata.type_width
        idx = self.type_indices.get(int.from_bytes(self.bytes(data + 8, w), "little"))
        if idx is None:
            raise RuntimeError("Type handle invalid")
        k = self.ptr(self.table + idx * 8)
        if not k:
            raise RuntimeError("Value class uninitialized")
        return k

    def decode(self, a: int, ftype: int) -> Any:
        bits = self.u32(ftype + 8)
        kind = (bits >> 16) & 0xFF
        if kind == 2:
            return bool(self.bytes(a, 1)[0])
        if kind == 3:
            return self.u16(a)
        if kind == 4:
            return struct.unpack("<b", self.bytes(a, 1))[0]
        if kind == 5:
            return self.bytes(a, 1)[0]
        if kind == 6:
            return struct.unpack("<h", self.bytes(a, 2))[0]
        if kind == 7:
            return self.u16(a)
        if kind == 8:
            return self.i32(a)
        if kind == 9:
            return self.u32(a)
        if kind == 10:
            return struct.unpack("<q", self.bytes(a, 8))[0]
        if kind == 11:
            return self.ptr(a)
        if kind == 12:
            return struct.unpack("<f", self.bytes(a, 4))[0]
        if kind == 13:
            return struct.unpack("<d", self.bytes(a, 8))[0]
        if kind in (17, 21):
            if kind == 17 or (bits >> 31):
                try:
                    k = self.type_class(ftype)
                    for f in self.get_fields(k):
                        if f["name"] == "value__":
                            return self.decode(a + (f["offset"] - 16), f["type"])
                    return OwnedRef(self, a, k, static_only=False, inline=True)
                except Exception:
                    # Uninitialized C# enum class in IL2CPP class table -> underlying int32
                    if kind == 17:
                        return self.i32(a)
                    raise
        if kind in (14, 18, 20, 28, 29, 21):
            return self.obj(self.ptr(a))
        raise RuntimeError(f"Unsupported field kind {kind}")

    def obj(self, a: int) -> Any:
        if not a:
            return None
        k = self.ptr(a)
        if k < 65536:
            return None
        n = self.name(k)
        if n == "System.String":
            length = self.i32(a + 16)
            if length < 0 or length > 65536:
                raise RuntimeError(f"Invalid string length {length}")
            return (
                self.bytes(a + 20, length * 2).decode("utf-16-le", errors="replace")
                if length
                else ""
            )
        is_val = (self.u32(k + 40) >> 31) & 1
        if is_val:
            return self.decode(a + 16, k + 32)
        return OwnedRef(self, a, k)


class OwnedRef:
    """Reference to an IL2CPP object, inline struct, or static class."""

    def __init__(
        self,
        ctx: OwnedContext,
        addr: int,
        klass: int,
        static_only: bool = False,
        inline: bool = False,
    ) -> None:
        self.c = ctx
        self.a = addr
        self.k = klass
        self.static_only = static_only
        self.inline = inline

    def class_name(self) -> str:
        return self.c.name(self.k)

    def field_names(self) -> List[str]:
        return [f["name"] for f in self.c.get_fields(self.k)]

    def get(self, name: str) -> Any:
        f, owner = self.c.field(self.k, name)
        if f["offset"] < 0:
            raise RuntimeError(f"Unsupported offset {f['offset']} for {name}")
        if self.static_only and not f["static"]:
            raise RuntimeError(f"Instance field {name} accessed on static ref")
        base = self.c.ptr(owner + 184) if f["static"] else self.a
        if not base:
            return None
        off = f["offset"] - (16 if (self.inline and not f["static"]) else 0)
        return self.c.decode(base + off, f["type"])

    def try_get_volatile(self, name: str, default: Any = None) -> Any:
        """try_get for a value that changes every frame: leave it out of validate_snapshot()."""
        try:
            f, _ = self.c.field(self.k, name)
            val = self.get(name)
            for n in (4, 8):
                self.c.used.pop((self.a + f["offset"], n), None)
            return val
        except Exception:
            return default

    def try_get(self, name: str, default: Any = None) -> Any:
        try:
            return self.get(name)
        except Exception:
            return default

    def try_any(self, *names: str, default: Any = None) -> Any:
        for name in names:
            try:
                return self.get(name)
            except Exception:
                continue
        return default

    def array_len(self) -> int:
        return self.c.ptr(self.a + 24)

    def at(self, index: int) -> Any:
        n = self.array_len()
        if not (0 <= index < n <= 100000):
            raise IndexError(f"Array index {index} out of bounds (len={n})")
        elem = self.c.ptr(self.k + 64)
        stride = self.c.i32(self.k + 260)
        if not (1 <= stride <= 65536):
            raise RuntimeError(f"Invalid array stride {stride}")
        return self.c.decode(self.a + 32 + index * stride, elem + 32)

    def as_array(self, limit: int = 300) -> List[Any]:
        if "[" not in self.class_name():
            return []
        n = min(self.array_len(), limit)
        return [self.at(i) for i in range(n)]

    def as_list(self, limit: int = 300) -> List[Any]:
        size = self.try_get("_size")
        items = self.try_get("_items")
        if not isinstance(size, int) or size < 0 or not isinstance(items, OwnedRef):
            return []
        cap = min(size, limit)
        return [items.at(i) for i in range(cap)]

    def as_dict(self, limit: int = 500) -> Dict[Any, Any]:
        count = self.try_any("_count", "count")
        entries = self.try_any("_entries", "entries")
        if not isinstance(count, int) or count <= 0 or not isinstance(entries, OwnedRef):
            return {}
        out: Dict[Any, Any] = {}
        cap = min(count, limit)
        for i in range(cap):
            try:
                entry = entries.at(i)
            except Exception:
                break
            if not isinstance(entry, OwnedRef):
                continue
            hc = entry.try_get("hashCode")
            if isinstance(hc, int) and hc < 0:
                continue
            key = entry.try_get("key")
            val = entry.try_get("value")
            if key is not None:
                out[key] = val
        return out
