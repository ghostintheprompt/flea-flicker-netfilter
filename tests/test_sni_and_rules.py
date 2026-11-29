"""Automated verification suite for flea-flicker-netfilter: TLS SNI, DNS A-record cache, and port-443 specificity."""

from __future__ import annotations

import os
import struct
import unittest

os.environ["FLEA_SKIP_STARTUP_DNS"] = "1"

from netfilter import PentestNetFilter
from sni_dns_inspector import (
    build_tls_client_hello,
    extract_tls_sni,
    hostname_matches_pattern,
    parse_dns_a_answers,
)


def _build_dns_response_with_compression(qname: str, ip_octets: tuple[int, int, int, int]) -> bytes:
    header = struct.pack("!HHHHHH", 0x4242, 0x8180, 1, 1, 0, 0)
    encoded_qname = b"".join(bytes([len(lbl)]) + lbl.encode("ascii") for lbl in qname.split(".")) + b"\x00"
    question = encoded_qname + struct.pack("!HH", 1, 1)  # TYPE A, CLASS IN
    # Name compression pointer 0xC00C pointing to offset 12 (the question qname)
    answer = struct.pack("!HHHIH", 0xC00C, 1, 1, 300, 4) + bytes(ip_octets)
    return header + question + answer


class FleaFlickerSniAndOrderingTests(unittest.TestCase):
    def test_01_rfc6066_tls_client_hello_sni_roundtrip(self) -> None:
        hello = build_tls_client_hello("v10.events.data.microsoft.com")
        self.assertEqual(extract_tls_sni(hello), "v10.events.data.microsoft.com")
        self.assertIsNone(extract_tls_sni(b"GET / HTTP/1.1\r\nHost: example.com\r\n\r\n"))

    def test_02_rfc1035_dns_response_compression_parser(self) -> None:
        pkt = _build_dns_response_with_compression("api.openai.com", (104, 18, 7, 12))
        answers = parse_dns_a_answers(pkt)
        self.assertEqual(answers, [("104.18.7.12", "api.openai.com")])

    def test_03_port443_specificity_and_tls_sni_blocks_ai_telemetry(self) -> None:
        nf = PentestNetFilter(config_file="ai_stealth_rules.json", stealth=True, stealth_level="basic")
        self.assertEqual(len(nf.rules), 54)

        # Realistic packet: raw IP dst_ip=104.18.7.12 on TCP/443 carrying TLS ClientHello SNI for api.openai.com.
        # Previously matched generic {"action": "allow", "port": 443} first and lacked SNI extraction.
        openai_pkt = {
            "src_ip": "10.0.2.15",
            "src_port": 54112,
            "dst_ip": "104.18.7.12",
            "dst_port": 443,
            "protocol": "TCP",
            "process_name": "curl",
            "raw_payload": build_tls_client_hello("api.openai.com"),
        }
        matched = nf.check_rules_with_stealth(openai_pkt)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["action"], "block")
        self.assertIn("openai.com", matched["destination"])

        # Subsequent non-ClientHello ACK/Data packet to the same IP (no raw_payload) still blocks via cached SNI!
        followup_pkt = {
            "src_ip": "10.0.2.15",
            "src_port": 54112,
            "dst_ip": "104.18.7.12",
            "dst_port": 443,
            "protocol": "TCP",
            "process_name": "curl",
            "raw_payload": b"\x17\x03\x03\x00\x20" + b"\xaa" * 32,
        }
        followup_rule = nf.check_rules_with_stealth(followup_pkt)
        self.assertIsNotNone(followup_rule)
        self.assertEqual(followup_rule["action"], "block")

    def test_04_dns_cache_enables_wildcard_block_and_benign_443_still_allows(self) -> None:
        nf = PentestNetFilter(config_file="ai_stealth_rules.json", stealth=True, stealth_level="basic")
        nf.ingest_dns_response(_build_dns_response_with_compression("telemetry.googleapis.com", (142, 250, 80, 42)))

        google_syn = {
            "src_ip": "10.0.2.15",
            "src_port": 55000,
            "dst_ip": "142.250.80.42",
            "dst_port": 443,
            "protocol": "TCP",
            "process_name": "python3",
            "raw_payload": b"",
        }
        matched = nf.check_rules_with_stealth(google_syn)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["action"], "block")
        self.assertEqual(matched["destination"], "*.googleapis.com")

        # Benign HTTPS destination from an unlisted process falls through cleanly to generic ALLOW port 443
        benign_https = {
            "src_ip": "10.0.2.15",
            "src_port": 55001,
            "dst_ip": "93.184.216.34",
            "dst_port": 443,
            "protocol": "TCP",
            "process_name": "custom_browser",
            "raw_payload": build_tls_client_hello("docs.example.org"),
        }
        allow_rule = nf.check_rules_with_stealth(benign_https)
        self.assertIsNotNone(allow_rule)
        self.assertEqual(allow_rule["action"], "allow")
        self.assertEqual(allow_rule["port"], 443)

    def test_05_exact_ip_matching_does_not_false_match_substring(self) -> None:
        self.assertTrue(hostname_matches_pattern("sub.openai.com", "*.openai.com"))
        self.assertFalse(hostname_matches_pattern("evilopenai.com", "*.openai.com"))

        nf = PentestNetFilter(config_file=None, stealth=False)
        nf.rules = [{"action": "block", "destination": "10.0.0.1", "description": "Exact IP block"}]
        pkt_other = {"src_ip": "10.0.2.15", "src_port": 1234, "dst_ip": "110.0.0.10", "dst_port": 80, "protocol": "TCP"}
        self.assertIsNone(nf.check_rules(pkt_other))


if __name__ == "__main__":
    unittest.main()
