import ctypes
import ctypes.util
import hashlib
import hmac
import json
import os
import sqlite3
import struct
import subprocess
from pathlib import Path

import httpx
import pytest

from app import archive, main, mcp_api
from app.qq_agent_register import implementation as qq_agents
from app.sources import registry
from app.sources.qq import qq
from app.sources.qq_engine import QQEngine, QQQueryError
from app.sources.qq_protobuf import decode_msg_content

ROOT = Path(__file__).resolve().parents[1]
DECRYPT_BIN = ROOT / "setup/qq-decrypt"


def _varint(v: int) -> bytes:
    out = bytearray()
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def _pb_bytes(field_no: int, data: bytes) -> bytes:
    return _varint((field_no << 3) | 2) + _varint(len(data)) + data


def _pb_int(field_no: int, val: int) -> bytes:
    return _varint((field_no << 3) | 0) + _varint(val)


def make_text_blob(text: str) -> bytes:
    text_elem = _pb_bytes(1, text.encode("utf-8"))
    msg_elem = _pb_int(1, 1) + _pb_bytes(2, text_elem)
    return _pb_bytes(1, msg_elem)


def _aes256_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """Use macOS CommonCrypto via ctypes so tests require no external crypto packages."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    out = ctypes.create_string_buffer(len(plaintext) + 16)
    out_len = ctypes.c_size_t(0)
    rc = lib.CCCrypt(
        0,  # kCCEncrypt
        0,  # kCCAlgorithmAES
        0,  # no padding
        key, 32,
        iv,
        plaintext, len(plaintext),
        out, len(plaintext) + 16,
        ctypes.byref(out_len),
    )
    assert rc == 0
    return out.raw[: out_len.value]


def encrypt_qq_db(plain_db: Path, out_db: Path, passphrase: str, hmac_alg: str = "sha1") -> None:
    raw = bytearray(plain_db.read_bytes())
    page_size = 4096
    hmac_lens = {"sha1": 20, "sha256": 32, "sha512": 64}
    hlen = hmac_lens[hmac_alg]
    reserve = (16 + hlen + 15) & ~15
    assert len(raw) % page_size == 0
    salt = os.urandom(16)
    enc_key = hashlib.pbkdf2_hmac("sha512", passphrase.encode("utf-8"), salt, 4000, 32)
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, 32)

    header = b"QQ_NT DB" + b"\x00" * (1024 - 8)
    encrypted_pages = bytearray()
    for idx in range(len(raw) // page_size):
        pgno = idx + 1
        page = bytearray(raw[idx * page_size : (idx + 1) * page_size])
        start = 16 if pgno == 1 else 0
        end = page_size - reserve
        iv = os.urandom(16)
        ct = _aes256_cbc_encrypt(enc_key, iv, bytes(page[start:end]))
        out_page = bytearray(page_size)
        if pgno == 1:
            out_page[:16] = salt
        out_page[start:end] = ct
        out_page[end : end + 16] = iv
        mac = hmac.new(mac_key, bytes(out_page[start : end + 16]) + struct.pack("<I", pgno), getattr(hashlib, hmac_alg)).digest()
        out_page[end + 16 : end + 16 + hlen] = mac
        encrypted_pages.extend(out_page)
    out_db.write_bytes(header + encrypted_pages)


def _wal_checksum_le(data: bytes, s1: int = 0, s2: int = 0):
    for i in range(0, len(data), 8):
        a, b = struct.unpack_from("<II", data, i)
        s1 = (s1 + a + s2) & 0xFFFFFFFF
        s2 = (s2 + b + s1) & 0xFFFFFFFF
    return s1, s2


def build_encrypted_wal(enc_db: Path, wal_out: Path, updated_plain_pages: dict[int, bytes], db_pages: int, passphrase: str) -> None:
    enc_raw = enc_db.read_bytes()[1024:]
    page_size = 4096
    reserve = 48
    salt = enc_raw[:16]
    enc_key = hashlib.pbkdf2_hmac("sha512", passphrase.encode("utf-8"), salt, 4000, 32)
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, 32)

    salt1, salt2 = 0x11223344, 0x55667788
    hdr = struct.pack(">IIIIIIII", 0x377F0682, 3007000, page_size, 0, salt1, salt2, 0, 0)
    s1, s2 = _wal_checksum_le(hdr[:24], 0, 0)
    hdr = hdr[:24] + struct.pack(">II", s1, s2)
    out = bytearray(hdr)

    items = list(updated_plain_pages.items())
    for i, (pgno, page) in enumerate(items):
        start = 16 if pgno == 1 else 0
        end = page_size - reserve
        iv = os.urandom(16)
        ct = _aes256_cbc_encrypt(enc_key, iv, bytes(page[start:end]))
        enc_page = bytearray(page_size)
        if pgno == 1:
            enc_page[:16] = salt
        enc_page[start:end] = ct
        enc_page[end : end + 16] = iv
        mac = hmac.new(mac_key, bytes(enc_page[start : end + 16]) + struct.pack("<I", pgno), hashlib.sha1).digest()
        enc_page[end + 16 : end + 16 + 20] = mac

        commit = db_pages if i == len(items) - 1 else 0
        fh_head = struct.pack(">IIII", pgno, commit, salt1, salt2)
        s1, s2 = _wal_checksum_le(fh_head[:8], s1, s2)
        s1, s2 = _wal_checksum_le(bytes(enc_page), s1, s2)
        out.extend(fh_head + struct.pack(">II", s1, s2))
        out.extend(enc_page)
    wal_out.write_bytes(out)


def _init_reserved_db(path: Path, reserve: int = 48) -> None:
    with sqlite3.connect(path) as con:
        con.execute("PRAGMA page_size=4096")
        con.execute("PRAGMA user_version=1")
    b = bytearray(path.read_bytes())
    b[20] = reserve
    b[105:107] = (4096 - reserve).to_bytes(2, "big")
    path.write_bytes(b)


def build_sample_qq_dir(base: Path) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(base / "group_info.db") as con:
        con.execute("CREATE TABLE group_list (group_code INTEGER PRIMARY KEY, group_name TEXT, remark_name TEXT)")
        con.execute("INSERT INTO group_list VALUES (10008, '27/28自动化考研全国择校8群', '')")
        con.execute("INSERT INTO group_list VALUES (10009, '普通闲聊群', '')")

    with sqlite3.connect(base / "profile_info.db") as con:
        con.execute("CREATE TABLE profile_info_v2 (uid TEXT, uin INTEGER, nick TEXT, remark TEXT)")
        con.execute("INSERT INTO profile_info_v2 VALUES ('u_alice', 11111, '学姐Alice', '北航学姐')")
        con.execute("INSERT INTO profile_info_v2 VALUES ('u_bob', 22222, '研友Bob', '')")

    with sqlite3.connect(base / "nt_msg.db") as con:
        con.execute(
            'CREATE TABLE group_msg_table ("40001" INTEGER PRIMARY KEY, "40003" INTEGER, "40011" INTEGER, '
            '"40012" INTEGER, "40020" TEXT, "40021" TEXT, "40027" INTEGER, "40030" INTEGER, "40033" INTEGER, '
            '"40050" INTEGER, "40090" TEXT, "40093" TEXT, "40800" BLOB)'
        )
        con.execute(
            'CREATE TABLE c2c_msg_table ("40001" INTEGER PRIMARY KEY, "40003" INTEGER, "40011" INTEGER, '
            '"40012" INTEGER, "40020" TEXT, "40021" TEXT, "40033" INTEGER, "40050" INTEGER, "40090" TEXT, '
            '"40093" TEXT, "40800" BLOB)'
        )
        rows = [
            (1, 101, 2, 0, "u_alice", "10008", 10008, 10008, 11111, 1766640000, "27考研上岸学姐", "学姐Alice",
             make_text_blob("28考研自动控制原理建议现在开始打数学基础")),
            (2, 102, 2, 0, "u_bob", "10008", 10008, 10008, 22222, 1766640100, "", "研友Bob",
             make_text_blob("请问28考研自动化强校有哪些推荐？")),
            (3, 103, 2, 0, "u_self", "10008", 10008, 10008, 99999, 1766640200, "我", "我",
             make_text_blob("关注28考研浙大、北航和哈工大自动化复试线")),
            (4, 104, 2, 0, "u_bob", "10009", 10009, 10009, 22222, 1766640300, "", "研友Bob",
             make_text_blob("晚上一起打球")),
        ]
        con.executemany("INSERT INTO group_msg_table VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.executemany(
            "INSERT INTO c2c_msg_table VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (10, 201, 2, 0, "u_self", "u_alice", 99999, 1766640400, "", "我", make_text_blob("学姐你好，想咨询28考研")),
                (11, 202, 2, 0, "u_alice", "u_alice", 11111, 1766640500, "", "学姐Alice", make_text_blob("没问题，随时问")),
            ],
        )
    return base


def test_qq_protobuf_decodes_elements():
    assert decode_msg_content(make_text_blob("28考研资料")) == ("text", "28考研资料")
    ark = _pb_bytes(1, _pb_int(1, 10) + _pb_bytes(11, _pb_bytes(1, json.dumps({"prompt": "[分享] 28考研大纲"}).encode())))
    assert decode_msg_content(ark) == ("link", "[卡片] [分享] 28考研大纲")
    pic = _pb_bytes(1, _pb_int(1, 2) + _pb_bytes(3, b""))
    assert decode_msg_content(pic) == ("image", "[图片]")
    # Real QQNT 7.x numeric wire tags (outer 40800, elementType 45002, text 45101, face 47602)
    nt_elem1 = _pb_int(45002, 1) + _pb_bytes(45101, "28考研加油".encode("utf-8"))
    nt_elem2 = _pb_int(45002, 6) + _pb_bytes(47602, "[吃糖]".encode("utf-8"))
    nt_blob = _pb_bytes(40800, nt_elem1) + _pb_bytes(40800, nt_elem2)
    assert decode_msg_content(nt_blob) == ("text", "28考研加油[吃糖]")


def test_qq_decrypt_binary_verifies_and_decrypts(tmp_path):
    assert DECRYPT_BIN.is_file()
    plain = tmp_path / "plain.db"
    with sqlite3.connect(plain) as con:
        con.execute("PRAGMA page_size=4096")
        con.execute("PRAGMA user_version=1")
    b = bytearray(plain.read_bytes())
    b[20] = 48
    b[105:107] = (4096 - 48).to_bytes(2, "big")
    plain.write_bytes(b)
    with sqlite3.connect(plain) as con:
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
        con.execute("INSERT INTO t VALUES (1, '28考研测试数据')")
        con.commit()
    enc = tmp_path / "enc.db"
    encrypt_qq_db(plain, enc, "#testQQKey@2026!")
    # Simulate QQNT SQLITE_FCNTL_CHUNK_SIZE pre-allocated trailing zero pages
    enc.write_bytes(enc.read_bytes() + b"\x00" * (4096 * 4))

    bad = subprocess.run([str(DECRYPT_BIN), "verify", "--db", str(enc)], input="wrong-key\n", capture_output=True, text=True)
    assert bad.returncode != 0

    good = subprocess.run([str(DECRYPT_BIN), "verify", "--db", str(enc)], input="#testQQKey@2026!\n", capture_output=True, text=True)
    assert good.returncode == 0
    meta = json.loads(good.stdout)
    assert meta["ok"] is True and meta["hmac"] == "sha1" and meta["kdf"] == "sha512" and meta["iter"] == 4000

    out = tmp_path / "out.db"
    dec = subprocess.run([str(DECRYPT_BIN), "decrypt", "--db", str(enc), "--out", str(out)],
                         input="#testQQKey@2026!\n", capture_output=True, text=True)
    assert dec.returncode == 0
    with sqlite3.connect(out) as con:
        assert con.execute("SELECT body FROM t WHERE id=1").fetchone()[0] == "28考研测试数据"


def test_qq_engine_queries_and_pagination(tmp_path, monkeypatch):
    monkeypatch.setenv("WF_QQ_ROOT", str(tmp_path / "qq-root"))
    src = build_sample_qq_dir(tmp_path / "src")
    engine = QQEngine(snapshot_dir=src, account_override="qq-test-account")
    try:
        sess = engine.query("/api/sessions", {"keyword": "27/28自动化考研"})
        assert len(sess["sessions"]) == 1
        chat = sess["sessions"][0]["username"]
        assert chat == "group:10008"
        assert sess["sessions"][0]["kind"] == "chatroom"

        msgs = engine.query("/api/messages", {"chat": chat, "limit": 2})
        assert len(msgs["messages"]) == 2
        assert msgs["has_more"] is True
        assert msgs["messages"][-1]["is_self"] is True
        assert "28考研" in msgs["messages"][-1]["text"]

        older = engine.query("/api/messages", {"chat": chat, "limit": 2, "before": msgs["next_before"]})
        assert len(older["messages"]) == 1
        assert older["messages"][0]["sender_name"] == "27考研上岸学姐"

        search = engine.query("/api/search", {"chat": chat, "keyword": "28考研"})
        assert len(search["messages"]) == 3

        with pytest.raises(QQQueryError, match="游标"):
            engine.query("/api/messages", {"chat": "group:10009", "before": msgs["next_before"]})
    finally:
        engine.close()


@pytest.mark.asyncio
async def test_gateway_qq_mcp_and_archive_isolation(isolated, tmp_path, monkeypatch):
    monkeypatch.setenv("WF_QQ_ROOT", str(tmp_path / "qq-root"))
    src = build_sample_qq_dir(tmp_path / "src")
    eng = QQEngine(snapshot_dir=src, account_override="qq-test-account")
    monkeypatch.setattr(qq, "_engine", eng)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://test",
            headers={"Authorization": "Bearer test-gateway-credential"},
        ) as client:
            assert (await client.put("/api/sources", json={"source": "qq"})).status_code == 200
            info = (await client.get("/api/mcp-info?source=qq")).json()
            assert info["server_name"] == "qq-reader" and info["enabled"] is False
            assert (await client.post("/mcp/qq", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})).status_code == 401
            assert (await client.put("/api/mcp/access?source=qq", json={"enabled": True, "confirm": True})).status_code == 200
            tok = (await client.post("/api/mcp-info/token?source=qq", json={"action": "reveal"})).json()["token"]
            init = await client.post(
                "/mcp/qq",
                headers={"Authorization": f"Bearer {tok}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            assert init.status_code == 200
            sid = init.headers["mcp-session-id"]
            listed = await client.post(
                "/mcp/qq",
                headers={"Authorization": f"Bearer {tok}", "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "list_sessions", "arguments": {"keyword": "27/28自动化考研"}}},
            )
            payload = json.loads(listed.json()["result"]["content"][0]["text"])
            assert payload["sessions"][0]["name"] == "27/28自动化考研全国择校8群"

        manager = archive.ArchiveManager("qq", "qq-test-account")
        cfg = manager.load_config()
        cfg.update(enabled=True, copy_media=False)
        manager.save_config(cfg)
        await manager._cycle(cfg)
        root = manager.root(cfg)
        with sqlite3.connect(root / "archive.db") as db:
            assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 6
    finally:
        await qq.stop()


def test_qq_agent_registration_entry(isolated, monkeypatch):
    monkeypatch.setenv("WD_AGENT_HOME", str(isolated.home))
    entry = qq_agents.server_entry("/fixture/reader", "/fixture/cfg")
    assert entry["args"][-2:] == ["--source", "qq"]
    assert qq_agents.SERVER == "qq-reader"


def test_qq_decrypt_merges_encrypted_wal(tmp_path):
    plain = tmp_path / "plain.db"
    _init_reserved_db(plain, reserve=48)
    with sqlite3.connect(plain) as con:
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
        con.execute("INSERT INTO t VALUES (1, '旧消息')")
        con.commit()
    enc = tmp_path / "enc.db"
    encrypt_qq_db(plain, enc, "#walPass2026!", hmac_alg="sha1")

    # Mutate plain DB to simulate newer committed pages and write them into an encrypted WAL
    before_bytes = plain.read_bytes()
    with sqlite3.connect(plain) as con:
        con.execute("INSERT INTO t VALUES (2, 'WAL新增28考研通知')")
        con.commit()
    after_bytes = plain.read_bytes()
    page_size = 4096
    updated_pages = {}
    total_pages = len(after_bytes) // page_size
    for pg in range(1, total_pages + 1):
        sl = after_bytes[(pg - 1) * page_size : pg * page_size]
        if pg * page_size > len(before_bytes) or sl != before_bytes[(pg - 1) * page_size : pg * page_size]:
            updated_pages[pg] = sl
    wal = tmp_path / "enc.db-wal"
    build_encrypted_wal(enc, wal, updated_pages, total_pages, "#walPass2026!")

    out = tmp_path / "merged.db"
    dec = subprocess.run(
        [str(DECRYPT_BIN), "decrypt", "--db", str(enc), "--wal", str(wal), "--out", str(out)],
        input="#walPass2026!\n",
        capture_output=True,
        text=True,
    )
    assert dec.returncode == 0
    with sqlite3.connect(out) as con:
        rows = con.execute("SELECT id, body FROM t ORDER BY id").fetchall()
        assert rows == [(1, "旧消息"), (2, "WAL新增28考研通知")]


def test_qq_engine_encrypted_numeric_706_schema_and_members(tmp_path, monkeypatch):
    """End-to-end encrypted QQNT 7.0.6 numeric-column multi-DB discovery, sync, and query."""
    passphrase = "#QQ706Key@2026!"
    data_root = tmp_path / "qq_data"
    nt_db = data_root / "nt_qq_abc123" / "nt_db"
    nt_db.mkdir(parents=True)
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()

    # group_info.db with QQNT 7.0.6 numeric columns (group_list + group_member3)
    g_plain = plain_dir / "group_info.db"
    _init_reserved_db(g_plain, reserve=48)
    with sqlite3.connect(g_plain) as con:
        con.execute('CREATE TABLE group_list ("60001" INTEGER PRIMARY KEY, "60007" TEXT, "60019" TEXT)')
        con.execute("INSERT INTO group_list VALUES (88808, '27/28自动化考研全国择校8群', '')")
        con.execute('CREATE TABLE group_member3 ("60001" INTEGER, "1000" TEXT, "1002" INTEGER, "20002" TEXT, "64003" TEXT)')
        con.execute("INSERT INTO group_member3 VALUES (88808, 'u_mentor', 33333, '自动化王老师', '28择校答疑-王老师')")
        con.commit()
    encrypt_qq_db(g_plain, nt_db / "group_info.db", passphrase, hmac_alg="sha1")

    # profile_info.db with QQNT 7.0.6 profile_info_v6 numeric columns + different HMAC (sha512, reserve=80)
    p_plain = plain_dir / "profile_info.db"
    _init_reserved_db(p_plain, reserve=80)
    with sqlite3.connect(p_plain) as con:
        con.execute('CREATE TABLE profile_info_v6 ("1000" TEXT PRIMARY KEY, "1002" INTEGER, "20002" TEXT, "20009" TEXT)')
        con.execute("INSERT INTO profile_info_v6 VALUES ('u_mentor', 33333, '自动化王老师', '择校老师')")
        con.commit()
    encrypt_qq_db(p_plain, nt_db / "profile_info.db", passphrase, hmac_alg="sha512")

    # nt_msg.db encrypted with sha1
    m_plain = plain_dir / "nt_msg.db"
    _init_reserved_db(m_plain, reserve=48)
    with sqlite3.connect(m_plain) as con:
        con.execute(
            'CREATE TABLE group_msg_table ("40001" INTEGER PRIMARY KEY, "40003" INTEGER, "40011" INTEGER, '
            '"40012" INTEGER, "40020" TEXT, "40021" TEXT, "40027" INTEGER, "40030" INTEGER, "40033" INTEGER, '
            '"40050" INTEGER, "40090" TEXT, "40093" TEXT, "40800" BLOB)'
        )
        con.execute(
            "INSERT INTO group_msg_table VALUES (1, 1, 2, 0, 'u_mentor', '88808', 88808, 88808, 33333, 1766650000, "
            "'28择校答疑-王老师', '自动化王老师', ?)",
            (make_text_blob("28考研自动化择校建议先看数学一和818自控真题"),),
        )
        con.commit()
    encrypt_qq_db(m_plain, nt_db / "nt_msg.db", passphrase, hmac_alg="sha1")

    monkeypatch.setenv("QQ_DATA_ROOT", str(data_root))
    monkeypatch.setenv("WF_QQ_ROOT", str(tmp_path / "qq_root"))
    eng = QQEngine()
    # Stub keychain so test never touches user's real macOS Keychain
    saved_keys = {}
    monkeypatch.setattr(eng, "_keychain", lambda op, acc, keys=None: saved_keys.setdefault(acc, keys) if op == "write" else saved_keys.get(acc, {}))
    try:
        # Before key is provided, status reports not ready / needs_key
        st0 = eng.query("/api/status", {})
        assert st0["ready"] is False and eng.state["code"] == "needs_key"

        # Supply both a bogus hex key and the real passphrase; engine should prefer passphrase and decrypt all DBs
        eng.candidates = ["hex:" + "00" * 32, passphrase]
        eng.sync(force=True)
        st1 = eng.query("/api/status", {})
        assert st1["ready"] is True

        sess = eng.query("/api/sessions", {"keyword": "27/28自动化考研全国择校8群"})
        assert len(sess["sessions"]) == 1 and sess["sessions"][0]["username"] == "group:88808"

        members = eng.query("/api/members", {"chat": "group:88808"})
        assert len(members["members"]) == 1 and members["members"][0]["name"] == "28择校答疑-王老师"

        contacts = eng.query("/api/contacts", {"keyword": "择校老师"})
        assert len(contacts["contacts"]) == 1

        found = eng.query("/api/search", {"chat": "group:88808", "keyword": "28考研"})
        assert len(found["messages"]) == 1 and "818自控" in found["messages"][0]["text"]
    finally:
        eng.close()


def test_qq_engine_mirror_fallback_and_canonical_account_id(tmp_path, monkeypatch):
    """When direct ~/Library/Containers/com.tencent.qq hits PermissionError, QQEngine falls back to
    the App-maintained Mirror directory and preserves the canonical account hash."""
    passphrase = "#MirrorKey2026!"
    qq_root = tmp_path / "QQCompanion"
    mirror_nt = qq_root / "Mirror/nt_qq_mirror1/nt_db"
    mirror_nt.mkdir(parents=True)
    plain = tmp_path / "plain_msg.db"
    _init_reserved_db(plain, reserve=48)
    with sqlite3.connect(plain) as con:
        con.execute(
            'CREATE TABLE group_msg_table ("40001" INTEGER PRIMARY KEY, "40003" INTEGER, "40011" INTEGER, '
            '"40012" INTEGER, "40020" TEXT, "40021" TEXT, "40027" INTEGER, "40030" INTEGER, "40033" INTEGER, '
            '"40050" INTEGER, "40090" TEXT, "40093" TEXT, "40800" BLOB)'
        )
        con.execute(
            "INSERT INTO group_msg_table VALUES (1, 1, 2, 0, 'u_1', '777', 777, 777, 123, 1766650000, '群友', '群友', ?)",
            (make_text_blob("镜像读取28考研信息成功"),),
        )
        con.commit()
    encrypt_qq_db(plain, mirror_nt / "nt_msg.db", passphrase, hmac_alg="sha1")
    canonical = "/Users/example/Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_mirror1/nt_db"
    (mirror_nt / ".mirror-meta.json").write_text(json.dumps({"canonical_source": canonical}), encoding="utf-8")

    monkeypatch.delenv("QQ_DATA_ROOT", raising=False)
    monkeypatch.setenv("WF_QQ_ROOT", str(qq_root))
    eng = QQEngine()
    # Simulate direct container PermissionError
    orig_scan = eng._scan_root
    monkeypatch.setattr(eng, "_scan_root", lambda p: (None, "permission_denied") if "Containers" in str(p) else orig_scan(p))
    expected_acc = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    monkeypatch.setattr(eng, "_keychain", lambda op, acc, keys=None: {"key": passphrase, "kdf": "sha512", "hmac": "sha1", "iter": "4000"} if op == "read" and acc == expected_acc else {})
    try:
        st = eng.query("/api/status", {})
        assert st["ready"] is True and st["account_id"] == expected_acc
        res = eng.query("/api/search", {"keyword": "28考研"})
        assert len(res["messages"]) == 1 and "镜像读取28考研信息成功" in res["messages"][0]["text"]
    finally:
        eng.close()


@pytest.mark.asyncio
async def test_ui_config_hide_dock_on_close_persists(isolated):
    # Legacy ui-config.json without hide_dock_on_close should still inherit default True
    main.settings.ui_config_file.parent.mkdir(parents=True, exist_ok=True)
    main.settings.ui_config_file.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app),
        base_url="http://test",
        headers={"Authorization": "Bearer test-gateway-credential"},
    ) as client:
        r0 = (await client.get("/api/ui-config")).json()
        assert r0["hide_dock_on_close"] is True
        r1 = (await client.put("/api/ui-config", json={"hide_dock_on_close": False})).json()
        assert r1["hide_dock_on_close"] is False
        r2 = (await client.get("/api/ui-config")).json()
        assert r2["hide_dock_on_close"] is False
        r3 = (await client.put("/api/ui-config", json={"hide_dock_on_close": True})).json()
        assert r3["hide_dock_on_close"] is True

