"""Pure-Python wire-level protobuf decoder for QQNT 40800 message bodies.

Supports both real QQNT 7.x numeric wire tags (outer repeated 40800, elementType 45002,
text 45101, pic 45402, face 47602, reply 47423, grayTip 48214/47705, ark 47901)
and simplified schema tags (outer repeated 1, elementType 1, submessages 2..12).
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple


def parse_protobuf_fields(blob: bytes) -> List[Tuple[int, int, Any]]:
    if len(blob) > 2 * 1024 * 1024:
        raise ValueError("message blob too large")
    offset = 0
    result: List[Tuple[int, int, Any]] = []

    def read_varint() -> int:
        nonlocal offset
        value = 0
        for shift in range(0, 70, 7):
            if offset >= len(blob):
                raise ValueError("truncated varint")
            byte = blob[offset]
            offset += 1
            value |= (byte & 0x7F) << shift
            if byte < 0x80:
                return value
        raise ValueError("invalid varint")

    while offset < len(blob):
        tag = read_varint()
        number, wire = tag >> 3, tag & 7
        if not number or len(result) >= 4096:
            raise ValueError("invalid protobuf tag")
        if wire == 0:
            value: Any = read_varint()
        elif wire == 1:
            if offset + 8 > len(blob):
                raise ValueError("truncated fixed64")
            value = blob[offset : offset + 8]
            offset += 8
        elif wire == 2:
            size = read_varint()
            if size > len(blob) - offset:
                raise ValueError("truncated bytes")
            value = blob[offset : offset + size]
            offset += size
        elif wire == 5:
            if offset + 4 > len(blob):
                raise ValueError("truncated fixed32")
            value = blob[offset : offset + 4]
            offset += 4
        else:
            raise ValueError("unsupported wire type")
        result.append((number, wire, value))
    return result


def _first_bytes(fields: List[Tuple[int, int, Any]], field_no: int) -> Optional[bytes]:
    for n, w, v in fields:
        if n == field_no and w == 2 and isinstance(v, (bytes, bytearray)):
            return bytes(v)
    return None


def _all_bytes(fields: List[Tuple[int, int, Any]], field_no: int) -> List[bytes]:
    return [bytes(v) for n, w, v in fields if n == field_no and w == 2 and isinstance(v, (bytes, bytearray))]


def _first_int(fields: List[Tuple[int, int, Any]], field_no: int) -> Optional[int]:
    for n, w, v in fields:
        if n == field_no and w == 0 and isinstance(v, int):
            return v
    return None


def _utf8(raw: Optional[bytes]) -> str:
    if not raw:
        return ""
    try:
        s = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if any(ord(c) < 32 and c not in "\t\r\n" for c in s):
        return ""
    return s


def _decode_ark_json(raw_json: str) -> str:
    try:
        obj = json.loads(raw_json)
    except Exception:
        return ""
    if not isinstance(obj, dict):
        return ""
    parts: List[str] = []
    prompt = obj.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        parts.append(prompt.strip())
    meta = obj.get("meta")
    if isinstance(meta, dict):
        for val in meta.values():
            if not isinstance(val, dict):
                continue
            for key in ("title", "desc", "contact", "summary", "tag", "fileName"):
                s = val.get(key)
                if isinstance(s, str) and s.strip() and s.strip() not in parts:
                    parts.append(s.strip())
    if parts:
        return "[卡片] " + " · ".join(parts[:3])
    return "[卡片消息]"


_GTIP_TAG = re.compile(r'<(\w+)\s+([^>]*)/?>')
_GTIP_ATTR = re.compile(r'(\w+)="([^"]*)"')


def _decode_gtip_xml(xml_text: str, uid_nicks: Dict[str, str]) -> str:
    parts: List[str] = []
    for tag, attr_str in _GTIP_TAG.findall(xml_text):
        attrs = dict(_GTIP_ATTR.findall(attr_str))
        if tag == "qq":
            uid = attrs.get("uin", "")
            nm = attrs.get("nm") or uid_nicks.get(uid) or attrs.get("jp") or ""
            if nm:
                parts.append(nm)
        elif tag == "nor":
            txt = attrs.get("txt", "")
            if txt:
                parts.append(txt)
    cleaned = "".join(parts).strip()
    return f"[系统消息] {cleaned}" if cleaned else "[系统消息]"


def _decode_qqnt_element(fields: List[Tuple[int, int, Any]], depth: int = 0) -> Tuple[str, str]:
    """Decode a real QQNT 7.x MsgElement whose elementType is field 45002."""
    etype = _first_int(fields, 45002)

    # 1: textElement (45101 = content)
    if etype == 1:
        return "text", _utf8(_first_bytes(fields, 45101))

    # 2: picElement (45402 = fileName)
    if etype == 2:
        return "image", "[图片]"

    # 3: fileElement
    if etype == 3:
        name = _utf8(_first_bytes(fields, 45402))
        return "file", f"[文件: {name}]" if name else "[文件]"

    # 4: pttElement (voice)
    if etype == 4:
        return "voice", "[语音]"

    # 5: videoElement
    if etype == 5:
        return "video", "[视频]"

    # 6: faceElement (47602 = faceText like '/捂脸' or '[吃糖]')
    if etype == 6:
        face = _utf8(_first_bytes(fields, 47602)).lstrip("/").strip("[]")
        return "emoji", f"[{face}]" if face else "[表情]"

    # 7: replyElement (47423 = repeated nested quoted MsgElement)
    if etype == 7:
        if depth < 2:
            qparts: List[str] = []
            for qb in _all_bytes(fields, 47423):
                try:
                    qf = parse_protobuf_fields(qb)
                    _, qt = _decode_qqnt_element(qf, depth + 1)
                    if qt:
                        qparts.append(qt)
                except ValueError:
                    pass
            quoted = "".join(qparts).strip()[:80]
            if quoted:
                return "other", f"[回复: {quoted}] "
        return "other", "[回复] "

    # 8: grayTipElement (48214 = <gtip> xml, 48210 = uid->nick entries, 47705/47714 = revoke)
    if etype == 8:
        uid_nicks: Dict[str, str] = {}
        for entry in _all_bytes(fields, 48210):
            try:
                ef = parse_protobuf_fields(entry)
                u = _utf8(_first_bytes(ef, 1005))
                n = _utf8(_first_bytes(ef, 1006))
                if u and n:
                    uid_nicks[u] = n
            except ValueError:
                pass
        xml_txt = _utf8(_first_bytes(fields, 48214))
        if xml_txt:
            return "system", _decode_gtip_xml(xml_txt, uid_nicks)
        revoker = _utf8(_first_bytes(fields, 47705)) or _utf8(_first_bytes(fields, 47714))
        suffix = _utf8(_first_bytes(fields, 47713))
        if revoker or suffix:
            msg = f"{revoker} 撤回了一条消息" if revoker else "撤回了一条消息"
            if suffix:
                msg += f"（{suffix}）"
            return "system", f"[系统消息] {msg}"
        return "system", "[系统消息]"

    # 10: arkElement (47901 = JSON string)
    if etype == 10:
        raw_json = _utf8(_first_bytes(fields, 47901))
        if raw_json:
            return "link", _decode_ark_json(raw_json)
        return "link", "[卡片消息]"

    # 11: marketFaceElement
    if etype == 11:
        name = _utf8(_first_bytes(fields, 45901)) or _utf8(_first_bytes(fields, 45902))
        return "emoji", f"[表情: {name}]" if name else "[表情]"

    # 16: multiForward / markdown
    if etype == 16:
        md = _utf8(_first_bytes(fields, 48301)) or _utf8(_first_bytes(fields, 45101))
        if md:
            return "text", md
        return "other", "[合并转发]"

    # Fallback: prefer text-like field 45101 if present
    txt = _utf8(_first_bytes(fields, 45101))
    if txt:
        return "text", txt
    return "other", "[暂未解析的消息]"


def _decode_simple_element(fields: List[Tuple[int, int, Any]]) -> Tuple[str, str]:
    """Decode simplified schema MsgElement (elementType on field 1, submessages 2..12)."""
    etype = _first_int(fields, 1)

    if etype == 1 or (etype is None and _first_bytes(fields, 2) is not None):
        sub_raw = _first_bytes(fields, 2)
        if sub_raw:
            sub = parse_protobuf_fields(sub_raw)
            content = _utf8(_first_bytes(sub, 1))
            if content:
                return "text", content
            at_name = _utf8(_first_bytes(sub, 9)) or _utf8(_first_bytes(sub, 5))
            if at_name:
                return "text", at_name if at_name.startswith("@") else "@" + at_name
        return "text", ""
    if etype == 2:
        return "image", "[图片]"
    if etype == 3:
        sub_raw = _first_bytes(fields, 4)
        name = ""
        if sub_raw:
            try:
                sub = parse_protobuf_fields(sub_raw)
                name = _utf8(_first_bytes(sub, 2)) or _utf8(_first_bytes(sub, 1))
            except ValueError:
                pass
        return "file", f"[文件: {name}]" if name else "[文件]"
    if etype == 4:
        return "voice", "[语音]"
    if etype == 5:
        return "video", "[视频]"
    if etype == 6:
        sub_raw = _first_bytes(fields, 7)
        face_txt = ""
        if sub_raw:
            try:
                sub = parse_protobuf_fields(sub_raw)
                face_txt = _utf8(_first_bytes(sub, 2))
            except ValueError:
                pass
        return "emoji", f"[表情: {face_txt}]" if face_txt else "[表情]"
    if etype == 7:
        return "other", "[回复] "
    if etype == 8:
        return "system", "[系统消息]"
    if etype == 10:
        sub_raw = _first_bytes(fields, 11)
        if sub_raw:
            try:
                sub = parse_protobuf_fields(sub_raw)
                raw_json = _utf8(_first_bytes(sub, 1))
                if raw_json:
                    return "link", _decode_ark_json(raw_json)
            except ValueError:
                pass
        return "link", "[卡片消息]"
    if etype == 11:
        return "emoji", "[表情]"
    return "other", "[暂未解析的消息]"


def _decode_element(elem_blob: bytes) -> Tuple[str, str]:
    fields = parse_protobuf_fields(elem_blob)
    if _first_int(fields, 45002) is not None:
        return _decode_qqnt_element(fields)
    return _decode_simple_element(fields)


def decode_msg_content(value: Any) -> Tuple[str, str]:
    """Decode QQNT 40800 BLOB (or plain text) into (kind, readable_text)."""
    if value is None:
        return "other", ""
    if isinstance(value, memoryview):
        value = bytes(value)
    if isinstance(value, str):
        return ("text", value) if value else ("other", "")
    if not isinstance(value, (bytes, bytearray)):
        return "other", str(value)
    blob = bytes(value)
    if not blob:
        return "other", ""
    try:
        top = parse_protobuf_fields(blob)
    except ValueError:
        txt = _utf8(blob)
        return ("text", txt) if txt else ("other", "[暂未解析的二进制消息]")

    # Real QQNT 7.x uses repeated field 40800; synthetic fixtures may use repeated field 1.
    elems = [bytes(v) for n, w, v in top if n == 40800 and w == 2 and isinstance(v, (bytes, bytearray))]
    if not elems:
        elems = [bytes(v) for n, w, v in top if n == 1 and w == 2 and isinstance(v, (bytes, bytearray))]
    if not elems:
        try:
            return _decode_element(blob)
        except ValueError:
            txt = _utf8(blob)
            return ("text", txt) if txt else ("other", "[暂未解析的结构化消息]")

    parts: List[str] = []
    kinds: List[str] = []
    for elem in elems:
        try:
            k, t = _decode_element(elem)
            kinds.append(k)
            if t:
                parts.append(t)
        except ValueError:
            kinds.append("other")
            parts.append("[暂未解析的消息片段]")

    joined = "".join(parts).strip()
    if "text" in kinds and joined:
        return "text", joined
    primary_kind = next((k for k in kinds if k != "other"), "other")
    return primary_kind, joined or f"[{primary_kind}]"
