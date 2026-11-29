"""Pure-stdlib RFC 6066 TLS ClientHello SNI parser, RFC 1035 DNS A-record parser, and wildcard hostname matcher."""

from __future__ import annotations

import ipaddress
import struct


def is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def hostname_matches_pattern(hostname: str | None, pattern: str) -> bool:
    """Match exact hostnames or '*.example.com' suffix wildcards (case-insensitive, RFC-safe)."""
    if not hostname or not pattern:
        return False
    h = hostname.rstrip(".").lower()
    p = pattern.rstrip(".").lower()
    if p.startswith("*."):
        suffix = p[2:]
        return h == suffix or h.endswith("." + suffix)
    return h == p


def extract_tls_sni(payload: bytes) -> str | None:
    """
    Extract Server Name Indication (SNI, RFC 6066 extension 0x0000) from a raw TLS ClientHello TCP payload.
    Returns lowercase hostname or None if payload is not a TLS ClientHello with SNI.
    """
    if len(payload) < 43:
        return None
    # TLS Record Header: ContentType 0x16 (Handshake), Version 0x0301..0x0304, Length (2B)
    content_type, major, _minor, record_len = struct.unpack("!BBBH", payload[:5])
    if content_type != 0x16 or major != 0x03:
        return None
    end = min(len(payload), 5 + record_len)

    # Handshake Header: HandshakeType 0x01 (ClientHello), Length (3B)
    if end < 9 or payload[5] != 0x01:
        return None
    hs_len = (payload[6] << 16) | (payload[7] << 8) | payload[8]
    hs_end = min(end, 9 + hs_len)

    # ClientVersion (2B) + Random (32B)
    pos = 9 + 2 + 32
    if pos + 1 > hs_end:
        return None

    # SessionID
    sid_len = payload[pos]
    pos += 1 + sid_len
    if pos + 2 > hs_end:
        return None

    # CipherSuites
    cs_len = struct.unpack("!H", payload[pos : pos + 2])[0]
    pos += 2 + cs_len
    if pos + 1 > hs_end:
        return None

    # CompressionMethods
    comp_len = payload[pos]
    pos += 1 + comp_len
    if pos + 2 > hs_end:
        return None

    # Extensions block
    ext_total_len = struct.unpack("!H", payload[pos : pos + 2])[0]
    pos += 2
    ext_end = min(hs_end, pos + ext_total_len)

    while pos + 4 <= ext_end:
        ext_type, ext_len = struct.unpack("!HH", payload[pos : pos + 4])
        pos += 4
        if pos + ext_len > ext_end:
            return None
        if ext_type == 0x0000 and ext_len >= 5:
            # ServerNameList length (2B)
            list_len = struct.unpack("!H", payload[pos : pos + 2])[0]
            s_pos = pos + 2
            s_end = min(pos + ext_len, s_pos + list_len)
            while s_pos + 3 <= s_end:
                name_type = payload[s_pos]
                name_len = struct.unpack("!H", payload[s_pos + 1 : s_pos + 3])[0]
                s_pos += 3
                if s_pos + name_len > s_end:
                    return None
                if name_type == 0x00:  # host_name
                    try:
                        return payload[s_pos : s_pos + name_len].decode("ascii").rstrip(".").lower()
                    except UnicodeDecodeError:
                        return None
                s_pos += name_len
        pos += ext_len

    return None


def build_tls_client_hello(server_name: str) -> bytes:
    """Build a minimal valid RFC-compliant TLS 1.2 ClientHello carrying the given SNI hostname (for testing/demos)."""
    host_bytes = server_name.encode("ascii")
    sni_entry = struct.pack("!BH", 0x00, len(host_bytes)) + host_bytes
    sni_list = struct.pack("!H", len(sni_entry)) + sni_entry
    sni_ext = struct.pack("!HH", 0x0000, len(sni_list)) + sni_list
    extensions = struct.pack("!H", len(sni_ext)) + sni_ext

    client_version = b"\x03\x03"
    random_bytes = b"\x11" * 32
    session_id = b"\x00"
    cipher_suites = struct.pack("!HH", 2, 0x1301)
    compression = b"\x01\x00"

    body = client_version + random_bytes + session_id + cipher_suites + compression + extensions
    hs_header = b"\x01" + struct.pack("!I", len(body))[1:]
    handshake = hs_header + body
    record = struct.pack("!BBBH", 0x16, 0x03, 0x01, len(handshake)) + handshake
    return record


def _decode_dns_name(buf: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    orig_next = offset
    hops = 0
    while offset < len(buf) and hops < 32:
        hops += 1
        length = buf[offset]
        if length == 0:
            if not jumped:
                orig_next = offset + 1
            break
        if (length & 0xC0) == 0xC0:
            if offset + 1 >= len(buf):
                break
            ptr = ((length & 0x3F) << 8) | buf[offset + 1]
            if not jumped:
                orig_next = offset + 2
                jumped = True
            offset = ptr
            continue
        offset += 1
        labels.append(buf[offset : offset + length].decode("ascii", errors="ignore"))
        offset += length
    return ".".join(labels).lower(), orig_next


def parse_dns_a_answers(udp_payload: bytes) -> list[tuple[str, str]]:
    """Parse RFC 1035 DNS response payload and return (ip_str, hostname) pairs for A records."""
    if len(udp_payload) < 12:
        return []
    _txid, flags, qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", udp_payload[:12])
    if (flags & 0x8000) == 0 or ancount == 0:  # Must be a response (QR=1) with answers
        return []

    pos = 12
    for _ in range(qdcount):
        _qname, pos = _decode_dns_name(udp_payload, pos)
        pos += 4
        if pos > len(udp_payload):
            return []

    results: list[tuple[str, str]] = []
    cname_map: dict[str, str] = {}
    for _ in range(ancount):
        if pos >= len(udp_payload):
            break
        rname, pos = _decode_dns_name(udp_payload, pos)
        if pos + 10 > len(udp_payload):
            break
        rtype, rclass, _ttl, rdlen = struct.unpack("!HHIH", udp_payload[pos : pos + 10])
        pos += 10
        if pos + rdlen > len(udp_payload):
            break
        rdata = udp_payload[pos : pos + rdlen]
        pos += rdlen
        if rclass == 1 and rtype == 5:  # CNAME
            cname_target, _ = _decode_dns_name(udp_payload, pos - rdlen)
            cname_map[cname_target] = rname
        elif rclass == 1 and rtype == 1 and rdlen == 4:  # A record
            ip_str = ".".join(str(b) for b in rdata)
            origin_host = cname_map.get(rname, rname)
            results.append((ip_str, origin_host))
            if origin_host != rname:
                results.append((ip_str, rname))
    return results


def rule_specificity_sort_key(index_and_rule: tuple[int, dict]) -> tuple[int, int, int]:
    """
    Ensure explicit BLOCK/DROP rules and destination/process-scoped rules evaluate BEFORE
    generic port-only ALLOW fallbacks (e.g., ALLOW port 443), preserving original relative order within tiers.
    """
    idx, rule = index_and_rule
    is_default = 1 if "default" in rule else 0
    action = str(rule.get("action", "")).lower()
    has_specific_selector = any(k in rule for k in ("destination", "process"))
    # Tier 0: block/reject rules with specific selectors
    # Tier 1: allow/other rules with specific selectors (destination or process)
    # Tier 2: generic port/protocol-only block rules
    # Tier 3: generic port/protocol-only allow fallbacks (e.g. {"action": "allow", "port": 443})
    # Tier 4: catch-all default rules
    if is_default:
        tier = 4
    elif has_specific_selector and action in ("block", "drop", "reject"):
        tier = 0
    elif has_specific_selector:
        tier = 1
    elif action in ("block", "drop", "reject"):
        tier = 2
    else:
        tier = 3
    return (tier, -len(rule), idx)
