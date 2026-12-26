"""Local read-only QQNT snapshot and query engine (macOS).

Reads encrypted/plaintext QQNT SQLite databases (nt_msg.db, group_info.db,
profile_info.db, recent_contact.db) into isolated 0700 snapshots via
setup/qq-decrypt, never modifying official QQ data.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .qq_protobuf import decode_msg_content

CAPABILITIES = {
    "sessions": True,
    "contacts": True,
    "messages": True,
    "search": True,
    "pagination": True,
    "members": True,
    "media": False,
    "is_self": True,
    "conversation_kind": True,
}

DB_FILES = ("nt_msg.db", "group_info.db", "profile_info.db", "recent_contact.db")


class QQQueryError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        self.status = status
        self.detail = detail
        super().__init__(detail)


def _platform_root() -> Path:
    return Path(os.environ.get("WF_PLATFORM_ROOT", Path(__file__).resolve().parents[3]))


def _qq_root() -> Path:
    return Path(os.environ.get("WF_QQ_ROOT", Path.home() / "Library/Application Support/QQCompanion"))


def _qq_container() -> Path:
    return Path(os.environ.get("QQ_CONTAINER", Path.home() / "Library/Containers/com.tencent.qq/Data"))


def _qq_mirror_root() -> Path:
    return _qq_root() / "Mirror"


def _qq_data_root() -> Path:
    override = os.environ.get("QQ_DATA_ROOT")
    if override:
        return Path(override)
    return _qq_container() / "Library/Application Support/QQ"


def _qq_app_path() -> Path:
    return Path(os.environ.get("QQ_APP_PATH", "/Applications/QQ.app"))


def _decrypt_bin() -> Path:
    return _platform_root() / "setup/qq-decrypt"


def _keychain_bin() -> Path:
    return _platform_root() / "setup/qq-keychain"


def _runtime_bin() -> Path:
    return _platform_root() / "setup/qq-runtime"


def _find_frida_inject() -> Optional[Path]:
    arch = "arm64" if os.uname().machine in ("arm64", "aarch64") else "x86_64"
    vendor_dir = _platform_root() / "wechat-realtime-reader/skills/wechat-db-keys/vendor/frida"
    bundled = vendor_dir / f"frida-inject-{arch}"
    staged_root = Path.home() / ".local/share/wechatdesk/frida"
    if staged_root.is_dir():
        for p in staged_root.glob("*/frida-inject"):
            if p.is_file() and os.access(p, os.X_OK):
                return p
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return bundled
    on_path = shutil.which("frida-inject")
    return Path(on_path) if on_path else None


def _iso_time(ts: float) -> str:
    if not ts:
        return ""
    if ts > 1e11:
        ts /= 1000.0
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _parse_timestamp(value: Any) -> float:
    s = str(value or "").strip()
    if not s:
        return 0.0
    if s.endswith("d") and s[:-1].isdigit():
        return time.time() - int(s[:-1]) * 86400.0
    try:
        v = float(s)
        if v > 1e11:
            v /= 1000.0
        return v
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        raise QQQueryError(400, "时间范围无效")


def _normalize_ts(raw: Any) -> float:
    try:
        v = float(raw or 0)
    except (TypeError, ValueError):
        return 0.0
    if v > 1e11:
        v /= 1000.0
    return v


def _fingerprints(source_dir: Path) -> List[Optional[Tuple[int, int, int]]]:
    sig: List[Optional[Tuple[int, int, int]]] = []
    for name in list(DB_FILES) + [f"{n}-wal" for n in DB_FILES]:
        p = source_dir / name
        try:
            st = p.stat()
            sig.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            sig.append(None)
    return sig


def _readonly_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    return con


def _table_names(con: sqlite3.Connection) -> set[str]:
    rows = con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r[0]) for r in rows}


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    rows = con.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(r[1]) for r in rows}


def _validate_sqlite(path: Path) -> bool:
    try:
        con = _readonly_db(path)
        try:
            rows = con.execute("PRAGMA quick_check").fetchall()
            return len(rows) == 1 and rows[0][0] == "ok"
        finally:
            con.close()
    except sqlite3.Error:
        return False


def _run_decrypt(args: List[str], key: Optional[str] = None, timeout: float = 30.0) -> Tuple[int, Dict[str, Any]]:
    binary = _decrypt_bin()
    if not binary.is_file():
        return 1, {"ok": False, "error": "decrypt_binary_missing"}
    stdin_data = ((key or "") + "\n").encode("utf-8") if key is not None else b"\n"
    try:
        proc = subprocess.run([str(binary)] + args, input=stdin_data, capture_output=True, timeout=timeout)
    except Exception as exc:
        return 1, {"ok": False, "error": type(exc).__name__}
    try:
        data = json.loads((proc.stdout or b"{}").decode("utf-8", errors="replace").strip() or "{}")
    except ValueError:
        data = {"ok": False, "error": "bad_decrypt_output"}
    return proc.returncode, data


def _extract_group_names(db_path: Path) -> Dict[str, str]:
    names: Dict[str, str] = {}
    if not db_path.is_file():
        return names
    try:
        con = _readonly_db(db_path)
    except sqlite3.Error:
        return names
    try:
        # Prefer group_list and group_detail_info* before other tables
        all_tables = sorted(
            _table_names(con),
            key=lambda t: (0 if t == "group_list" else 1 if t.startswith("group_detail_info") else 2, t),
        )
        for table in all_tables:
            if "member" in table.lower():
                continue
            cols = _columns(con, table)
            code_col = next(
                (c for c in ("60001", "group_code", "groupCode", "40027", "40030", "group_uin", "uin", "id") if c in cols),
                None,
            )
            remark_col = next((c for c in ("60019", "remark_name", "remarkName") if c in cols), None)
            name_col = next((c for c in ("60007", "group_name", "groupName", "name", "nick") if c in cols), None)
            if not code_col or not (remark_col or name_col):
                continue
            sel = [
                f'"{code_col}"',
                f'"{remark_col}"' if remark_col else "''",
                f'"{name_col}"' if name_col else "''",
            ]
            for row in con.execute(f'SELECT {", ".join(sel)} FROM "{table}"'):
                code = str(row[0] or "").strip()
                if not code or code == "0":
                    continue
                nm = str(row[1] or "").strip() or str(row[2] or "").strip()
                if nm and code not in names:
                    names[code] = nm
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return names


def _extract_group_members(db_path: Path, group_code: str) -> List[Dict[str, Any]]:
    members: List[Dict[str, Any]] = []
    if not db_path.is_file() or not group_code:
        return members
    try:
        con = _readonly_db(db_path)
    except sqlite3.Error:
        return members
    try:
        tables = [t for t in sorted(_table_names(con)) if "member" in t.lower()]
        for table in tables:
            cols = _columns(con, table)
            code_col = next((c for c in ("60001", "group_code", "groupCode", "40027", "40030") if c in cols), None)
            uid_col = next((c for c in ("1000", "uid", "member_uid", "40020") if c in cols), None)
            uin_col = next((c for c in ("1002", "uin", "member_uin", "40033") if c in cols), None)
            card_col = next((c for c in ("64003", "card_name", "cardName", "40090") if c in cols), None)
            nick_col = next((c for c in ("20002", "nick", "nickname", "40093") if c in cols), None)
            if not code_col or not (uid_col or uin_col):
                continue
            sel = [
                f'"{uid_col}"' if uid_col else "''",
                f'"{uin_col}"' if uin_col else "''",
                f'"{card_col}"' if card_col else "''",
                f'"{nick_col}"' if nick_col else "''",
            ]
            for uid, uin, card, nick in con.execute(
                f'SELECT {", ".join(sel)} FROM "{table}" WHERE CAST("{code_col}" AS TEXT) = ?',
                (group_code,),
            ):
                u = str(uid or "").strip() or str(uin or "").strip()
                if not u:
                    continue
                name = str(card or "").strip() or str(nick or "").strip() or u
                members.append({
                    "username": u,
                    "uin": str(uin or "").strip() or None,
                    "name": name,
                    "card_name": str(card or "").strip() or None,
                    "nick": str(nick or "").strip() or None,
                })
            if members:
                break
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return members


def _extract_profiles(db_path: Path) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Return (uid_to_name, uin_to_name)."""
    by_uid: Dict[str, str] = {}
    by_uin: Dict[str, str] = {}
    if not db_path.is_file():
        return by_uid, by_uin
    try:
        con = _readonly_db(db_path)
    except sqlite3.Error:
        return by_uid, by_uin
    try:
        tables = sorted(
            _table_names(con),
            key=lambda t: (0 if t.startswith("profile_info") and "fts" not in t else 1, t),
        )
        for table in tables:
            if "fts" in table.lower():
                continue
            cols = _columns(con, table)
            uid_col = next((c for c in ("1000", "uid", "nt_uid", "40020") if c in cols), None)
            uin_col = next((c for c in ("1002", "1001", "uin", "qq", "40033") if c in cols), None)
            remark_col = next((c for c in ("20009", "remark", "remark_name", "1003", "20003") if c in cols), None)
            nick_col = next((c for c in ("20002", "nick", "nickname", "nick_name", "name") if c in cols), None)
            if not (uid_col or uin_col) or not (remark_col or nick_col):
                continue
            sel = [
                f'"{uid_col}"' if uid_col else "''",
                f'"{uin_col}"' if uin_col else "''",
                f'"{remark_col}"' if remark_col else "''",
                f'"{nick_col}"' if nick_col else "''",
            ]
            for uid, uin, rem, nick in con.execute(f'SELECT {", ".join(sel)} FROM "{table}"'):
                name = str(rem or "").strip() or str(nick or "").strip()
                if not name:
                    continue
                if uid and str(uid).strip() and str(uid).strip() not in by_uid:
                    by_uid[str(uid).strip()] = name
                if uin and str(uin).strip() not in ("", "0") and str(uin).strip() not in by_uin:
                    by_uin[str(uin).strip()] = name
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return by_uid, by_uin


def _extract_recent(db_path: Path) -> Dict[str, Tuple[int, float, int]]:
    """Return map of normalized chat_id -> (chat_type, last_time, unread)."""
    out: Dict[str, Tuple[int, float, int]] = {}
    if not db_path.is_file():
        return out
    try:
        con = _readonly_db(db_path)
    except sqlite3.Error:
        return out
    try:
        for table in sorted(_table_names(con)):
            cols = _columns(con, table)
            peer_col = next((c for c in ("peer_uid", "peerUid", "peer_id", "40021") if c in cols), None)
            type_col = next((c for c in ("chat_type", "chatType", "type") if c in cols), None)
            time_col = next((c for c in ("msg_time", "msgTime", "last_time", "update_time", "40050") if c in cols), None)
            unread_col = next((c for c in ("unread_cnt", "unreadCnt", "unread_count", "unread") if c in cols), None)
            if not peer_col:
                continue
            sel = [
                f'"{peer_col}"',
                f'"{type_col}"' if type_col else "0",
                f'"{time_col}"' if time_col else "0",
                f'"{unread_col}"' if unread_col else "0",
            ]
            for peer, ctype, tm, unread in con.execute(f'SELECT {", ".join(sel)} FROM "{table}"'):
                p = str(peer or "").strip()
                if not p:
                    continue
                ct = int(ctype or 0)
                key = f"group:{p}" if (ct == 2 or p.isdigit()) else f"c2c:{p}"
                out[key] = (ct, _normalize_ts(tm), int(unread or 0))
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return out


class QQEngine:
    """Thread-safe QQNT snapshot manager, key-capture controller, and query engine."""

    def __init__(self, snapshot_dir: Optional[Path] = None, account_override: Optional[str] = None) -> None:
        self.lock = threading.RLock()
        self.root = _qq_root()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cache_dir = Path(tempfile.mkdtemp(prefix="snapshot-", dir=str(self.root)))
        self.runtime_app = self.root / "Runtime/QQ.app"
        self.snapshot_override = snapshot_dir
        self.account_override = account_override
        self.source_dir: Optional[Path] = None
        self.current_dir: Optional[Path] = None
        self.signature: Optional[List[Optional[Tuple[int, int, int]]]] = None
        self.updated: Optional[float] = None
        self.chosen_chat: str = ""
        self.keys_by_account: Dict[str, Dict[str, str]] = {}
        self.candidates: List[str] = []
        self.runtime_ready = False
        self.managed_pid: Optional[int] = None
        self.capture_proc: Optional[subprocess.Popen] = None
        self.capture_thread: Optional[threading.Thread] = None
        self.state: Dict[str, Any] = {"code": "idle", "title": "等待 QQ 连接", "detail": ""}
        self.notices: List[str] = []
        self._last_sync_at = 0.0

        if self.snapshot_override is not None:
            self._init_offline(self.snapshot_override, account_override or "qq-offline")

    def close(self) -> None:
        with self.lock:
            self._stop_capture()
            shutil.rmtree(self.cache_dir, ignore_errors=True)

    def _init_offline(self, src: Path, account_id: str) -> None:
        dest = self.cache_dir / "offline"
        dest.mkdir(mode=0o700, exist_ok=True)
        for name in DB_FILES:
            p = src / name
            if p.is_file():
                rc, res = _run_decrypt(["decrypt", "--db", str(p), "--out", str(dest / name)], key="")
                if rc != 0 or not res.get("ok"):
                    shutil.copy2(p, dest / name)
        self.source_dir = src
        self.current_dir = dest
        self.account_override = account_id
        self.signature = _fingerprints(src)
        self.updated = time.time()
        self.state = {"code": "connected", "title": "离线快照 · 验证模式", "detail": "仅读取指定目录"}

    def account_id(self) -> Optional[str]:
        if self.account_override:
            return self.account_override
        if not self.source_dir:
            return None
        # Keep account hash stable whether reading directly from ~/Library/Containers/com.tencent.qq
        # or from the App-maintained Mirror directory.
        meta_file = self.source_dir / ".mirror-meta.json"
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text("utf-8"))
                canonical = str(meta.get("canonical_source") or "").strip()
                if canonical:
                    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            except Exception:
                pass
        return hashlib.sha256(str(self.source_dir).encode("utf-8")).hexdigest()

    def _set_state(self, code: str, title: str, detail: str = "") -> None:
        self.state = {"code": code, "title": title, "detail": detail, "updated": self.updated, "managed": bool(self.managed_pid)}

    def _notice(self, text: str) -> None:
        self.notices.append(text)
        self.notices = self.notices[-5:]

    # ------------------------------------------------------------------ Keychain
    def _keychain(self, op: str, account: str, keys: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        helper = _keychain_bin()
        if not re.fullmatch(r"[a-f0-9]{64}", account or ""):
            return {}
        if helper.is_file():
            payload: Dict[str, Any] = {"op": op, "account": account}
            if keys is not None:
                payload["keys"] = keys
            try:
                proc = subprocess.run([str(helper)], input=json.dumps(payload).encode("utf-8"), capture_output=True, timeout=10)
                res = json.loads((proc.stdout or b"{}").decode("utf-8", errors="replace") or "{}")
                if res.get("ok"):
                    return res.get("keys") or {}
            except Exception:
                pass
        # Fallback to 0600 file if keychain helper unavailable
        cfg_file = Path.home() / ".config/wechat-realtime-reader/qq-keys.json"
        try:
            all_keys = json.loads(cfg_file.read_text("utf-8")) if cfg_file.is_file() else {}
        except Exception:
            all_keys = {}
        if op == "read":
            return all_keys.get(account) or {}
        if op == "write" and keys:
            cfg_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            all_keys[account] = keys
            fd, tmp = tempfile.mkstemp(dir=str(cfg_file.parent))
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(all_keys, f, indent=2)
            os.replace(tmp, cfg_file)
            os.chmod(cfg_file, 0o600)
            return keys
        return {}

    # ------------------------------------------------------------------ Discovery & Sync
    def _scan_root(self, root: Path) -> Tuple[Optional[Path], Optional[str]]:
        try:
            if not root.exists():
                return None, "missing"
            candidates: List[Tuple[float, Path]] = []
            for entry in root.iterdir():
                if not entry.is_dir() or not entry.name.startswith("nt_qq_"):
                    continue
                nt_db = entry / "nt_db"
                msg_db = nt_db / "nt_msg.db"
                if msg_db.is_file():
                    wal = nt_db / "nt_msg.db-wal"
                    mtime = max(msg_db.stat().st_mtime, wal.stat().st_mtime if wal.is_file() else 0.0)
                    candidates.append((mtime, nt_db))
            if not candidates:
                return None, "no_account"
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1], None
        except PermissionError:
            return None, "permission_denied"

    def _discover_account_dir(self) -> Tuple[Optional[Path], Optional[str]]:
        override = os.environ.get("QQ_DATA_ROOT")
        if override:
            return self._scan_root(Path(override))
        direct, err = self._scan_root(_qq_data_root())
        if direct is not None:
            return direct, None
        # Fallback to App-maintained APFS mirror (populated by the GUI app with native TCC access).
        mirrored, m_err = self._scan_root(_qq_mirror_root())
        if mirrored is not None:
            return mirrored, None
        return None, err or m_err

    def _qq_pids(self) -> List[int]:
        try:
            res = subprocess.run(["/bin/ps", "-axo", "pid=,comm="], capture_output=True, text=True, timeout=4)
            pids = []
            for line in res.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    comm = parts[1].strip()
                    if comm == "/Applications/QQ.app/Contents/MacOS/QQ" or comm == str(self.runtime_app / "Contents/MacOS/QQ"):
                        pids.append(int(parts[0]))
            return pids
        except Exception:
            return []

    def _verify_candidate(self, db_path: Path, cand: str) -> Optional[Dict[str, str]]:
        rc, res = _run_decrypt(["verify", "--db", str(db_path)], key=cand)
        if rc == 0 and res.get("ok"):
            return {
                "key": cand,
                "kdf": str(res.get("kdf") or "sha512"),
                "hmac": str(res.get("hmac") or "sha1"),
                "iter": str(res.get("iter") or 4000),
                "header_offset": str(res.get("header_offset") or 1024),
            }
        return None

    def _build_snapshot(self, src_dir: Path, key_info: Dict[str, str]) -> Path:
        for attempt in range(3):
            sig_before = _fingerprints(src_dir)
            if sig_before[0] is None:
                raise QQQueryError(503, "QQ 消息数据库尚未就绪")
            staging = Path(tempfile.mkdtemp(prefix="snap-", dir=str(self.cache_dir)))
            try:
                copied = []
                for name in DB_FILES:
                    src = src_dir / name
                    if not src.is_file():
                        continue
                    shutil.copy2(src, staging / name)
                    wal = src_dir / f"{name}-wal"
                    if wal.is_file():
                        shutil.copy2(wal, staging / f"{name}-wal")
                    copied.append(name)
                sig_after = _fingerprints(src_dir)
                if sig_before != sig_after:
                    shutil.rmtree(staging, ignore_errors=True)
                    continue
                plain_dir = Path(tempfile.mkdtemp(prefix="plain-", dir=str(self.cache_dir)))
                try:
                    for name in copied:
                        use_strict = name == "nt_msg.db"
                        args = [
                            "decrypt",
                            "--db", str(staging / name),
                            "--out", str(plain_dir / name),
                            "--kdf", key_info.get("kdf", "auto") if use_strict else "auto",
                            "--hmac", key_info.get("hmac", "auto") if use_strict else "auto",
                            "--iter", str(key_info.get("iter", "4000")) if use_strict else "0",
                        ]
                        wal_copy = staging / f"{name}-wal"
                        if wal_copy.is_file():
                            args.extend(["--wal", str(wal_copy)])
                        rc, res = _run_decrypt(args, key=key_info.get("key", ""))
                        if rc != 0 or not res.get("ok") or not _validate_sqlite(plain_dir / name):
                            if name == "nt_msg.db":
                                raise QQQueryError(503, "QQ 数据库密钥未通过验证或快照不完整")
                            (plain_dir / name).unlink(missing_ok=True)
                    return plain_dir
                except Exception:
                    shutil.rmtree(plain_dir, ignore_errors=True)
                    raise
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        raise QQQueryError(503, "QQ 正在写入数据库，请稍后重试")

    def sync(self, force: bool = False) -> None:
        with self.lock:
            if self.snapshot_override is not None:
                return
            now = time.time()
            if not force and self.current_dir is not None and (now - self._last_sync_at) < 4.0:
                return
            self._last_sync_at = now

            src_dir, err = self._discover_account_dir()
            if err == "permission_denied":
                self.current_dir = None
                self._set_state("permission_denied", "等待授权读取 QQ 数据",
                                "点击「一键连接 QQ」自动申请目录权限并完成连接。")
                return
            if not src_dir:
                self.current_dir = None
                self._set_state("account_wait", "未找到 QQ 账号数据", "请先在本机打开并登录 QQ，然后刷新重试。")
                return

            if self.source_dir != src_dir:
                self.source_dir = src_dir
                self.current_dir = None
                self.signature = None

            acc = self.account_id()
            assert acc is not None
            key_info = self.keys_by_account.get(acc)
            if not key_info:
                saved = self._keychain("read", acc)
                if saved and saved.get("key"):
                    key_info = saved
                    self.keys_by_account[acc] = saved

            # Check if unencrypted or key valid
            msg_db = src_dir / "nt_msg.db"
            if not key_info:
                # Try unencrypted check first
                verified = self._verify_candidate(msg_db, "")
                if verified:
                    key_info = verified
                    self.keys_by_account[acc] = verified
            if not key_info and self.candidates:
                # Prefer passphrase candidates (decrypt all DBs) before per-DB hex derived keys
                ordered = sorted(self.candidates, key=lambda c: (1 if c.startswith("hex:") else 0))
                for cand in ordered:
                    verified = self._verify_candidate(msg_db, cand)
                    if verified:
                        key_info = verified
                        self.keys_by_account[acc] = verified
                        self._keychain("write", acc, verified)
                        self._notice("已捕获并保存 QQ 数据库密钥")
                        break

            if not key_info:
                self._set_state("needs_key", "需要首次连接 QQ 获取数据库密钥",
                                "QQ 本地数据库已加密。点击「首次连接 QQ…」通过临时副本提取一次密钥（不修改官方 QQ）。")
                return

            sig = _fingerprints(src_dir)
            if self.current_dir is not None and sig == self.signature and not force:
                return

            try:
                new_plain = self._build_snapshot(src_dir, key_info)
            except PermissionError:
                self._set_state("permission_denied", "缺少 QQ 数据目录读取权限",
                                "请允许读取 ~/Library/Containers/com.tencent.qq/Data。")
                return
            except QQQueryError as exc:
                # If key failed (e.g. QQ updated/rotated key), clear cached memory key
                if "密钥" in exc.detail:
                    self.keys_by_account.pop(acc, None)
                    self._set_state("needs_key", "QQ 数据库密钥需要重新验证", exc.detail)
                else:
                    self._set_state("sync_error", "QQ 快照同步未完成", exc.detail)
                return

            old = self.current_dir
            self.current_dir = new_plain
            self.signature = sig
            self.updated = time.time()
            self._set_state("connected", "QQ 已连接", "本地只读快照同步中")
            if old and old != new_plain:
                shutil.rmtree(old, ignore_errors=True)

    # ------------------------------------------------------------------ Guided Key Capture
    def _stop_capture(self) -> None:
        if self.capture_proc and self.capture_proc.poll() is None:
            try:
                self.capture_proc.terminate()
                self.capture_proc.wait(timeout=3)
            except Exception:
                try:
                    self.capture_proc.kill()
                except Exception:
                    pass
        self.capture_proc = None

    def prepare_runtime(self) -> None:
        with self.lock:
            app_src = _qq_app_path()
            if not app_src.is_dir():
                self._set_state("prepare_error", "未找到 /Applications/QQ.app", "请先安装 macOS 版 QQ。")
                return
            self._set_state("preparing", "正在准备 QQ 临时副本", "仅复制并临时签名，不修改官方 QQ。")
            self.runtime_ready = False
            try:
                info_plist = app_src / "Contents/Info.plist"
                ver = subprocess.check_output(["/usr/bin/plutil", "-extract", "CFBundleVersion", "raw", "-o", "-", str(info_plist)], text=True).strip()
                sver = subprocess.check_output(["/usr/bin/plutil", "-extract", "CFBundleShortVersionString", "raw", "-o", "-", str(info_plist)], text=True).strip()
                marker_val = f"{ver}-{sver}"
                parent = self.runtime_app.parent
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                marker = parent / "version.txt"
                if marker.is_file() and marker.read_text("utf-8").strip() == marker_val:
                    if subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(self.runtime_app)], capture_output=True).returncode == 0:
                        self.runtime_ready = True
                        self._set_state("runtime_ready", "QQ 临时副本已就绪", "可退出官方 QQ 并启动临时副本取钥。")
                        return
                staging = parent / f"staging-{int(time.time() * 1000)}.app"
                ent = _platform_root() / "wechat-realtime-reader/skills/wechat-db-keys/references/capture-entitlements.plist"
                subprocess.run(["/usr/bin/ditto", "--noextattr", "--noqtn", str(app_src), str(staging)], check=True, timeout=300)
                subprocess.run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", "--entitlements", str(ent), str(staging)],
                               check=True, capture_output=True, timeout=180)
                subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staging)],
                               check=True, capture_output=True, timeout=90)
                if self.runtime_app.exists():
                    shutil.rmtree(self.runtime_app, ignore_errors=True)
                staging.rename(self.runtime_app)
                marker.write_text(marker_val, "utf-8")
                self.runtime_ready = True
                self._set_state("runtime_ready", "QQ 临时副本已就绪", "确认退出官方 QQ 后将挂载取钥监听。")
            except Exception as exc:
                self._set_state("prepare_error", "QQ 临时副本准备失败", f"未改动官方 QQ（{type(exc).__name__}）。")

    def start_runtime_capture(self) -> None:
        with self.lock:
            if not self.runtime_ready or not self.runtime_app.is_dir():
                raise QQQueryError(409, "请先准备 QQ 临时副本")
            if self._qq_pids():
                raise QQQueryError(409, "官方 QQ 仍在运行，请先完全退出 QQ 后再启动临时副本")
            frida_bin = _find_frida_inject()
            hook_js = Path(__file__).with_name("qq_hook.js")
            qq_exec = self.runtime_app / "Contents/MacOS/QQ"
            if not qq_exec.is_file() or not frida_bin or not hook_js.is_file():
                raise QQQueryError(503, "缺少 QQ 取钥运行组件（Runtime/QQ.app / frida-inject）")

            self._set_state("capturing", "正在启动临时 QQ 并监听密钥", "启动后如提示登录请扫码/确认，系统会自动捕获数据库密钥。")
            self._stop_capture()

            env = dict(os.environ)
            env["HOME"] = str(_qq_container())
            env["CFFIXED_USER_HOME"] = str(_qq_container())
            cmd = [str(frida_bin), "-f", str(qq_exec), "-s", str(hook_js)]
            self.capture_proc = subprocess.Popen(
                cmd,
                cwd=str(_qq_container()),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            def _watch() -> None:
                assert self.capture_proc is not None and self.capture_proc.stdout is not None
                for line in self.capture_proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if ev.get("type") == "send" and isinstance(ev.get("payload"), dict):
                        ev = ev["payload"]
                    kind = ev.get("type")
                    if kind == "installed" and isinstance(ev.get("pid"), int):
                        self.managed_pid = ev["pid"]
                    elif kind == "candidate":
                        val = str(ev.get("value") or "")
                        if val:
                            with self.lock:
                                if val not in self.candidates:
                                    self.candidates.append(val)
                                    self.candidates = self.candidates[-128:]
                                self.sync(force=True)
                                if self.current_dir is not None:
                                    self._set_state("connected", "QQ 已连接并保存密钥", "可点击「恢复官方 QQ」切回正式客户端。")
                                    break

            self.capture_thread = threading.Thread(target=_watch, daemon=True)
            self.capture_thread.start()

    def handle_command(self, op: str) -> None:
        if op == "prepare":
            threading.Thread(target=self.prepare_runtime, daemon=True).start()
        elif op == "start_runtime":
            self.start_runtime_capture()
        elif op == "restored":
            with self.lock:
                self._stop_capture()
                self.managed_pid = None
                self.sync(force=True)
        elif op == "retry":
            with self.lock:
                self.sync(force=True)

    # ------------------------------------------------------------------ Queries
    def _detect_self_ids(self, msg_con: sqlite3.Connection, tables: set[str]) -> Tuple[Optional[str], Optional[str]]:
        if "c2c_msg_table" in tables:
            cols = _columns(msg_con, "c2c_msg_table")
            if "40020" in cols and "40021" in cols:
                row = msg_con.execute(
                    'SELECT "40020", "40033" FROM c2c_msg_table WHERE "40020" IS NOT NULL AND "40021" IS NOT NULL '
                    'AND "40020" != "" AND "40021" != "" AND "40020" != "40021" LIMIT 1'
                ).fetchone() if "40033" in cols else msg_con.execute(
                    'SELECT "40020", NULL FROM c2c_msg_table WHERE "40020" IS NOT NULL AND "40021" IS NOT NULL '
                    'AND "40020" != "" AND "40021" != "" AND "40020" != "40021" LIMIT 1'
                ).fetchone()
                if row:
                    return (str(row[0]) or None, str(row[1]) if row[1] else None)
        return None, None

    def _msg_columns(self, con: sqlite3.Connection, table: str) -> Dict[str, str]:
        cols = _columns(con, table)
        is_group = table == "group_msg_table"
        chat_col = next((c for c in (("40027", "40030", "40021") if is_group else ("40021", "40020")) if c in cols), "")
        return {
            "chat": f'CAST("{chat_col}" AS TEXT)' if chat_col else "''",
            "mid": 'CAST("40001" AS TEXT)' if "40001" in cols else "CAST(rowid AS TEXT)",
            "seq": '"40003"' if "40003" in cols else ('"40001"' if "40001" in cols else "rowid"),
            "sender_uid": 'CAST("40020" AS TEXT)' if "40020" in cols else "''",
            "sender_uin": 'CAST("40033" AS TEXT)' if "40033" in cols else "''",
            "ts": 'CASE WHEN "40050" > 100000000000 THEN "40050"/1000.0 ELSE "40050" END' if "40050" in cols else "0.0",
            "card": 'CAST("40090" AS TEXT)' if "40090" in cols else "''",
            "nick": 'CAST("40093" AS TEXT)' if "40093" in cols else "''",
            "content": '"40800"' if "40800" in cols else "NULL",
            "mtype": '"40011"' if "40011" in cols else "0",
            "subtype": '"40012"' if "40012" in cols else "0",
        }

    def _sessions_list(self, cur: Path) -> List[Dict[str, Any]]:
        msg_path = cur / "nt_msg.db"
        if not msg_path.is_file():
            raise QQQueryError(503, "QQ 消息库尚未就绪")
        group_names = _extract_group_names(cur / "group_info.db")
        uid_names, uin_names = _extract_profiles(cur / "profile_info.db")
        recent = _extract_recent(cur / "recent_contact.db")

        con = _readonly_db(msg_path)
        try:
            tables = _table_names(con)
            sessions: Dict[str, Dict[str, Any]] = {}
            if "group_msg_table" in tables:
                mc = self._msg_columns(con, "group_msg_table")
                if mc["chat"] != "''":
                    for row in con.execute(f'SELECT {mc["chat"]} AS cid, MAX({mc["ts"]}) AS max_ts FROM group_msg_table GROUP BY cid'):
                        cid = str(row[0] or "").strip()
                        if not cid or cid == "0":
                            continue
                        chat_id = f"group:{cid}"
                        ts = float(row[1] or 0)
                        rec = recent.get(chat_id)
                        sessions[chat_id] = {
                            "username": chat_id,
                            "name": group_names.get(cid) or f"QQ群 {cid}",
                            "kind": "chatroom",
                            "last_time": _iso_time(max(ts, rec[1] if rec else 0.0)),
                            "_ts": max(ts, rec[1] if rec else 0.0),
                            "unread": rec[2] if rec else None,
                        }
            if "c2c_msg_table" in tables:
                mc = self._msg_columns(con, "c2c_msg_table")
                if mc["chat"] != "''":
                    for row in con.execute(
                        f'SELECT {mc["chat"]} AS cid, MAX({mc["ts"]}) AS max_ts, MAX({mc["nick"]}) AS nick, MAX({mc["card"]}) AS card '
                        'FROM c2c_msg_table GROUP BY cid'
                    ):
                        cid = str(row[0] or "").strip()
                        if not cid or cid == "0":
                            continue
                        chat_id = f"c2c:{cid}"
                        ts = float(row[1] or 0)
                        rec = recent.get(chat_id)
                        name = uid_names.get(cid) or uin_names.get(cid) or str(row[2] or "").strip() or str(row[3] or "").strip() or cid
                        sessions[chat_id] = {
                            "username": chat_id,
                            "name": name,
                            "kind": "friend",
                            "last_time": _iso_time(max(ts, rec[1] if rec else 0.0)),
                            "_ts": max(ts, rec[1] if rec else 0.0),
                            "unread": rec[2] if rec else None,
                        }
            # Include groups from group_info.db even if no local messages cached yet
            for gid, gname in group_names.items():
                chat_id = f"group:{gid}"
                if chat_id not in sessions:
                    rec = recent.get(chat_id)
                    ts = rec[1] if rec else 0.0
                    sessions[chat_id] = {
                        "username": chat_id,
                        "name": gname,
                        "kind": "chatroom",
                        "last_time": _iso_time(ts),
                        "_ts": ts,
                        "unread": rec[2] if rec else None,
                    }
        finally:
            con.close()

        items = sorted(sessions.values(), key=lambda x: (x["_ts"], x["username"]), reverse=True)
        for it in items:
            it.pop("_ts", None)
        return items

    @staticmethod
    def _encode_cursor(account: str, chat: str, ts: float, mid: str, src: str) -> str:
        raw = json.dumps([account, chat, ts, mid, src], separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_cursor(value: str, account: str, chat: str) -> Tuple[float, str, str]:
        padded = value + "=" * (-len(value) % 4)
        try:
            parts = json.loads(base64.urlsafe_b64decode(padded))
        except Exception:
            raise QQQueryError(400, "分页游标无效，或不属于当前账号和会话")
        if not isinstance(parts, list) or len(parts) != 5 or parts[0] != account or parts[1] != chat:
            raise QQQueryError(400, "分页游标无效，或不属于当前账号和会话")
        try:
            return float(parts[2]), str(parts[3]), str(parts[4])
        except (TypeError, ValueError):
            raise QQQueryError(400, "分页游标无效")

    def query(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = dict(params or {})
        with self.lock:
            self.sync(force=False)
            acc = self.account_id()
            if path == "/api/status":
                ready = self.current_dir is not None and bool(acc)
                return {
                    "source": "qq",
                    "account_id": acc,
                    "ready": ready,
                    "capabilities": CAPABILITIES,
                    "freshness": {"state": "fresh" if ready else "unavailable"},
                    "updated": self.updated,
                    "receive_only": True,
                }
            if self.current_dir is None or not acc:
                raise QQQueryError(503, self.state.get("detail") or self.state.get("title") or "QQ 尚未连接")
            expected = str(params.get("_account") or "")
            if expected and expected != acc:
                raise QQQueryError(409, "QQ 账号已变化，已取消本次读取")

            cur = self.current_dir
            try:
                limit = int(params.get("limit") or 60)
            except (TypeError, ValueError):
                raise QQQueryError(400, "查询数量无效")
            limit = max(1, min(limit, 1000))
            keyword = str(params.get("keyword") or "").strip().lower()
            kind_filter = str(params.get("kind") or "").strip()

            base: Dict[str, Any] = {
                "source": "qq",
                "account_id": acc,
                "snapshot_revision": self.updated,
                "freshness": {"state": "fresh"},
            }

            if path in ("/api/sessions", "/api/active-chat"):
                all_sessions = self._sessions_list(cur)
                filtered = [
                    s for s in all_sessions
                    if (not keyword or keyword in (s["name"] + " " + s["username"]).lower())
                    and (not kind_filter or s["kind"] == kind_filter)
                ]
                if path == "/api/active-chat":
                    try:
                        top = max(1, min(int(params.get("top") or 5), 20))
                    except (TypeError, ValueError):
                        top = 5
                    active = next((s for s in filtered if s["username"] == self.chosen_chat), None)
                    if active is None and filtered:
                        active = filtered[0]
                    return {
                        **base,
                        "active": active,
                        "candidates": filtered[:top],
                        "estimate": True,
                        "signal": "qq.selected_or_recent",
                        "note": "QQ：所选会话或最近活跃会话，不代表当前前台窗口。",
                    }
                return {**base, "sessions": filtered[:limit], "total": len(filtered)}

            uid_names, uin_names = _extract_profiles(cur / "profile_info.db")
            group_names = _extract_group_names(cur / "group_info.db")

            if path == "/api/contacts":
                contacts: List[Dict[str, Any]] = []
                for uid, name in sorted(uid_names.items()):
                    if not keyword or keyword in (uid + " " + name).lower():
                        contacts.append({"username": f"c2c:{uid}", "name": name, "kind": "friend"})
                for gid, name in sorted(group_names.items()):
                    if not keyword or keyword in (gid + " " + name).lower():
                        contacts.append({"username": f"group:{gid}", "name": name, "kind": "chatroom"})
                return {**base, "contacts": contacts[:limit]}

            if path == "/api/members":
                chat_id = str(params.get("chat") or "").strip()
                if not chat_id:
                    raise QQQueryError(400, "chat is required")
                gid = chat_id[6:] if chat_id.startswith("group:") else chat_id
                return {**base, "chat": chat_id, "members": _extract_group_members(cur / "group_info.db", gid)}

            if path not in ("/api/messages", "/api/search"):
                raise QQQueryError(501, "QQ 暂不支持此能力（媒体读取）")

            chat = str(params.get("chat") or "").strip()
            if path == "/api/messages" and not chat:
                raise QQQueryError(400, "chat is required")
            sender_filter = str(params.get("sender") or "").strip()

            con = _readonly_db(cur / "nt_msg.db")
            try:
                tables = _table_names(con)
                self_uid, self_uin = self._detect_self_ids(con, tables)
                segments: List[str] = []
                sql_args: List[Any] = []

                target_tables: List[Tuple[str, str]] = []
                if chat.startswith("group:"):
                    if "group_msg_table" in tables:
                        target_tables.append(("group_msg_table", chat[6:]))
                elif chat.startswith("c2c:"):
                    if "c2c_msg_table" in tables:
                        target_tables.append(("c2c_msg_table", chat[4:]))
                elif chat:
                    if chat.isdigit() and "group_msg_table" in tables:
                        target_tables.append(("group_msg_table", chat))
                    elif "c2c_msg_table" in tables:
                        target_tables.append(("c2c_msg_table", chat))
                else:
                    if "group_msg_table" in tables:
                        target_tables.append(("group_msg_table", ""))
                    if "c2c_msg_table" in tables:
                        target_tables.append(("c2c_msg_table", ""))

                for tbl, peer_id in target_tables:
                    mc = self._msg_columns(con, tbl)
                    prefix = "group:" if tbl == "group_msg_table" else "c2c:"
                    seg = (
                        f"SELECT '{prefix}' || {mc['chat']} AS chat_id, {mc['mid']} AS mid, "
                        f"CAST({mc['seq']} AS INTEGER) AS seq_num, {mc['sender_uid']} AS suid, "
                        f"{mc['sender_uin']} AS suin, {mc['ts']} AS ts, {mc['card']} AS card, "
                        f"{mc['nick']} AS nick, {mc['content']} AS content, "
                        f"CAST({mc['mtype']} AS INTEGER) AS mtype, CAST({mc['subtype']} AS INTEGER) AS subtype, "
                        f"'{tbl}' AS src FROM \"{tbl}\""
                    )
                    if peer_id:
                        seg += f" WHERE {mc['chat']} = ?"
                        sql_args.append(peer_id)
                    segments.append(seg)

                if not segments:
                    return {**base, "messages": [], "has_more": False, "next_before": None, "next_after": params.get("after")}

                where: List[str] = []
                if sender_filter:
                    where.append("(suid = ? OR suin = ?)")
                    sql_args.extend([sender_filter, sender_filter])
                if params.get("before"):
                    bts, bmid, bsrc = self._decode_cursor(str(params["before"]), acc, chat)
                    where.append("(ts, mid, src) < (?, ?, ?)")
                    sql_args.extend([bts, bmid, bsrc])
                if params.get("after"):
                    ats, amid, asrc = self._decode_cursor(str(params["after"]), acc, chat)
                    where.append("(ts, mid, src) > (?, ?, ?)")
                    sql_args.extend([ats, amid, asrc])
                if params.get("since"):
                    where.append("ts >= ?")
                    sql_args.append(_parse_timestamp(params["since"]))
                if params.get("until"):
                    where.append("ts <= ?")
                    sql_args.append(_parse_timestamp(params["until"]))

                query_sql = "SELECT * FROM (" + " UNION ALL ".join(segments) + ")"
                if where:
                    query_sql += " WHERE " + " AND ".join(where)
                query_sql += " ORDER BY ts DESC, mid DESC, src DESC"

                matched: List[Dict[str, Any]] = []
                for row in con.execute(query_sql, sql_args):
                    kind, text = decode_msg_content(row["content"])
                    suid = str(row["suid"] or "").strip()
                    suin = str(row["suin"] or "").strip()
                    card = str(row["card"] or "").strip()
                    nick = str(row["nick"] or "").strip()
                    sender_name = card or uid_names.get(suid) or nick or uin_names.get(suin) or suin or suid
                    if keyword and keyword not in text.lower() and keyword not in sender_name.lower():
                        continue
                    is_self: Optional[bool] = None
                    if self_uid and suid:
                        is_self = (suid == self_uid)
                    elif self_uin and suin:
                        is_self = (suin == self_uin)
                    mid = str(row["mid"] or "")
                    src = str(row["src"] or "")
                    ts = float(row["ts"] or 0.0)
                    identity = f"{src}:{mid}"
                    lid_hash = hashlib.sha256(identity.encode("utf-8")).digest()
                    local_id = int.from_bytes(lid_hash[:8], "big") & ((1 << 63) - 1)
                    sender_id = suid or suin
                    cur_str = self._encode_cursor(acc, chat, ts, mid, src)
                    matched.append({
                        "source": "qq",
                        "account_id": acc,
                        "chat": str(row["chat_id"]),
                        "message_id": identity,
                        "server_id": mid,
                        "local_id": local_id,
                        "seq": int(row["seq_num"] or 0) or int(ts * 1_000_000),
                        "cursor": cur_str,
                        "sender": sender_id,
                        "sender_name": sender_name,
                        "is_self": is_self,
                        "kind": kind,
                        "type": int(row["mtype"] or 0),
                        "sub_type": int(row["subtype"] or 0),
                        "time": _iso_time(ts),
                        "text": text,
                        "extra": {"source_table": src, "sender_uin": suin} if suin else {"source_table": src},
                    })
                    if len(matched) > limit:
                        break
            finally:
                con.close()

            page = matched[:limit]
            # Gateway contract expects ascending chronological order within page
            asc = list(reversed(page))
            return {
                **base,
                "messages": asc,
                "has_more": len(matched) > limit,
                "next_before": page[-1]["cursor"] if page else None,
                "next_after": page[0]["cursor"] if page else params.get("after"),
            }
