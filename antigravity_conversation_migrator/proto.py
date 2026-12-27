"""
Pure-Python Protobuf Wire Encoder / Decoder
===========================================
Handles wire types 0 (Varint), 1 (64-bit), 2 (Length-delimited), 5 (32-bit), and tag
operations without external dependencies (no protoc or grpc required).
"""

import urllib.parse
from typing import Callable, Iterator, List, Tuple, Any, Optional

def _read_varint(buf: bytes, offset: int) -> Tuple[int, int]:
    """Returns (value, next offset)."""
    val = 0
    for shift in range(0, 70, 7):
        if offset >= len(buf):
            raise ValueError("Truncated protobuf data: incomplete varint")
        byte = buf[offset]
        offset += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, offset
    raise ValueError("Invalid protobuf data: varint longer than 10 bytes")

def _iter_proto_fields(buf: bytes) -> Iterator[Tuple[int, int, Any, int, int]]:
    """Yields (field_number, wire_type, value, start, end) for each top-level field."""
    offset = 0
    while offset < len(buf):
        start = offset
        tag, offset = _read_varint(buf, offset)
        fn, wire = tag >> 3, tag & 7
        if fn == 0:
            raise ValueError("Invalid protobuf data: field number 0")
        if wire == 0:
            val, offset = _read_varint(buf, offset)
        elif wire in (1, 2, 5):
            if wire == 2:
                size, offset = _read_varint(buf, offset)
            else:
                size = 8 if wire == 1 else 4
            if size > len(buf) - offset:
                raise ValueError(f"Truncated protobuf data: field {fn} needs {size} bytes, {len(buf) - offset} left")
            val = buf[offset:offset + size]
            offset += size
        else:
            raise ValueError(f"Unsupported wire type {wire} in field {fn}")
        yield fn, wire, val, start, offset

def decode_proto_fields(buf: bytes) -> List[Tuple[int, int, Any]]:
    """
    Decodes serialized protobuf wire format into a list of (field_number, wire_type, value).
    Varints decode to int; all other wire types decode to their raw bytes.
    Raises ValueError on malformed input: a partial result would lose fields when re-encoded.
    """
    return [(fn, wire, val) for fn, wire, val, _, _ in _iter_proto_fields(buf)]

def encode_varint(val: int) -> bytes:
    """Encodes an integer into standard protobuf varint bytes."""
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)

def encode_field(fn: int, wire: int, data: Any) -> bytes:
    """Encodes a single protobuf field (tag + payload)."""
    tag = (fn << 3) | wire
    tag_bytes = encode_varint(tag)
    if wire == 0:
        return tag_bytes + encode_varint(data)
    elif wire == 2:
        if isinstance(data, str):
            data = data.encode('utf-8')
        return tag_bytes + encode_varint(len(data)) + data
    elif wire in (1, 5):
        return tag_bytes + data
    raise ValueError(f"Unsupported wire type {wire}")

def add_or_replace_field(raw_blob: bytes, fn: int, wire: int, data: Any) -> bytes:
    """
    Inserts or replaces a specific top-level field number in a protobuf payload.
    Copies all other fields byte for byte.
    """
    new_field_bytes = encode_field(fn, wire, data)
    out = bytearray()
    replaced = False
    for cur_fn, _, _, start, end in _iter_proto_fields(raw_blob):
        if cur_fn != fn:
            out.extend(raw_blob[start:end])
        elif not replaced:
            # Readers use the last occurrence, so later duplicates must not survive.
            replaced = True
            out.extend(new_field_bytes)
    if not replaced:
        out.extend(new_field_bytes)
    return bytes(out)

def _get_descriptor_uri(descriptor: bytes) -> str:
    for fn, wire, val in decode_proto_fields(descriptor):
        if fn == 1 and wire == 2:
            return val.decode("utf-8", errors="ignore")
    return ""

def _same_uri_text(a: str, b: str) -> bool:
    """True when two URIs differ only in percent-encoding or letter case."""
    return urllib.parse.unquote(a).lower() == urllib.parse.unquote(b).lower()

def set_cascade_metadata_project_id(
    raw_blob: bytes,
    project_id: str,
    title: Optional[str] = None,
    conversation_id: Optional[str] = None,
    workspace_uri: Optional[str] = None,
    is_workspace: Optional[Callable[[str], bool]] = None
) -> bytes:
    """
    Sets project_id (subfield 18), conversation_id (subfield 6), workspace_uri (subfield 7)
    and workspace descriptor (subfield 1) inside CascadeMetadata (Field 17), as well as
    top-level Workspace Info (Field 9) of a CascadeTrajectorySummary (raw_summary).
    Also strips any accidental top-level Field 18 and ensures Field 15 title is aligned.

    An omitted value leaves the stored one as it is. Workspaces are only added when none is
    stored. A stored URI changes only when is_workspace says that it is another address of
    workspace_uri, for example after the folder moved to another drive.
    """
    if project_id == "outside-of-project":
        workspace_uri = None
    matches = is_workspace or (lambda uri: _same_uri_text(uri, workspace_uri))

    def updated_uri(stored: str) -> str:
        if workspace_uri and not _same_uri_text(stored, workspace_uri) and matches(stored):
            return workspace_uri
        return stored

    def updated_descriptor(descriptor: bytes) -> bytes:
        stored = _get_descriptor_uri(descriptor)
        new = updated_uri(stored)
        # Other subfields hold Git metadata of the folder.
        return descriptor if new == stored else add_or_replace_field(descriptor, 1, 2, new)

    new_descriptor = encode_field(1, 2, workspace_uri) + encode_field(3, 2, b"") if workspace_uri else b""

    def updated_metadata(metadata: bytes) -> bytes:
        out = bytearray()
        present = set()
        for fn, wire, val in decode_proto_fields(metadata):
            if fn in (6, 18) and fn in present:
                continue
            present.add(fn)
            if fn == 1 and wire == 2:
                val = updated_descriptor(val)
            elif fn == 7 and wire == 2:
                stored = val.decode("utf-8", errors="ignore")
                new = updated_uri(stored)
                val = val if new == stored else new
            elif fn == 6 and conversation_id:
                wire, val = 2, conversation_id
            elif fn == 18 and project_id:
                wire, val = 2, project_id
            out.extend(encode_field(fn, wire, val))
        if workspace_uri and 1 not in present:
            out.extend(encode_field(1, 2, new_descriptor))
        if conversation_id and 6 not in present:
            out.extend(encode_field(6, 2, conversation_id))
        if workspace_uri and 7 not in present:
            out.extend(encode_field(7, 2, workspace_uri))
        if project_id and 18 not in present:
            out.extend(encode_field(18, 2, project_id))
        return bytes(out)

    out = bytearray()
    present = set()
    for fn, wire, val in decode_proto_fields(raw_blob or b""):
        if fn == 18:
            # Strip accidental top-level field 18
            continue
        present.add(fn)
        if fn == 9 and wire == 2:
            val = updated_descriptor(val)
        elif fn == 15 and wire == 2 and title:
            val = add_or_replace_field(val, 1, 2, title)
        elif fn == 17 and wire == 2:
            val = updated_metadata(val)
        out.extend(encode_field(fn, wire, val))

    if workspace_uri and 9 not in present:
        out.extend(encode_field(9, 2, new_descriptor))
    if not raw_blob and title:
        out.extend(encode_field(15, 2, encode_field(1, 2, title)))
    if 17 not in present:
        metadata = updated_metadata(b"")
        if metadata:
            out.extend(encode_field(17, 2, metadata))
    return bytes(out)

def get_cascade_metadata_project_id(raw_blob: bytes) -> Optional[str]:
    """
    Extracts the project_id (subfield 18) from CascadeMetadata (Field 17).
    """
    if not raw_blob:
        return None
    try:
        fields = decode_proto_fields(raw_blob)
        for fn, wire, val in fields:
            if fn == 17 and wire == 2 and isinstance(val, bytes):
                subfields = decode_proto_fields(val)
                for sfn, sw, sv in subfields:
                    if sfn == 18 and isinstance(sv, bytes):
                        return sv.decode("utf-8", errors="ignore")
                    elif sfn == 18 and isinstance(sv, str):
                        return sv
    except ValueError:
        pass
    return None

def get_cascade_metadata_conversation_id(raw_blob: bytes) -> Optional[str]:
    """
    Extracts the conversation_id (subfield 6) from CascadeMetadata (Field 17).
    """
    if not raw_blob:
        return None
    try:
        fields = decode_proto_fields(raw_blob)
        for fn, wire, val in fields:
            if fn == 17 and wire == 2 and isinstance(val, bytes):
                subfields = decode_proto_fields(val)
                for sfn, sw, sv in subfields:
                    if sfn == 6 and isinstance(sv, bytes):
                        return sv.decode("utf-8", errors="ignore")
                    elif sfn == 6 and isinstance(sv, str):
                        return sv
    except ValueError:
        pass
    return None
