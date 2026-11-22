# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Address and credential patterns for repository privacy checks."""
import ipaddress
import re

IPV4_OCTET = r'(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|0?[0-9]{1,2})'
IPV4_ADDRESS = rf'(?<![\w.])(?:{IPV4_OCTET}\.){{3}}{IPV4_OCTET}(?!\w|\.\d)'
IPV6_CANDIDATE = re.compile(r'(?<![\w:.-])[0-9a-f]*:[0-9a-f:.]*+(?![\w:-]|\.\w)', re.I)

DNS_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
NETWORK_SUFFIX = r'(?:home\.arpa|localdomain|local|internal|lan|corp|intranet)'
# For suffixes also used as attributes, distinguish a bare host label from
# mixed-case identifiers such as Path.home. URLs and email give host context.
BARE_DNS_LABEL = rf'(?:(?-i:{DNS_LABEL})|(?-i:{DNS_LABEL.upper()})|(?=[a-z0-9-]*-){DNS_LABEL})'
INTERNAL_HOST = (
    rf'(?<![\w.-])(?:(?:{DNS_LABEL}\.)+{NETWORK_SUFFIX}|'
    rf'(?:(?:(?<=//)|(?<=@))(?:{DNS_LABEL}\.)+|(?:{BARE_DNS_LABEL}\.)+)(?:home|private))'
    r'(?![\w(-]|\.[\w.-])'
)
HOST_CONTEXT = r'\b(?:(?:ssh|scp)\s+(?:[\w.-]+@)?|host(?:name)?\s*[=:]\s*)'
EMAIL_ADDRESS = re.compile(
    rf"\b[a-z0-9.!#$%&'*+/=?^_\x60{{|}}~-]+@(?P<domain>(?:{DNS_LABEL}\.)+[a-z]{{2,}})"
    r"(?![\w-]|\.[\w-])", re.I | re.ASCII)
EXAMPLE_DOMAINS = (
    'example.com', 'example.net', 'example.org', 'example', 'test', 'invalid', 'localhost',
)
BASE64_PART = r'[a-zA-Z0-9_+/-]+={0,2}'
TOKEN = re.compile(
    r'(?<![\w-])(?:'
    r'(?:gh[pousr]_|github_pat_|glpat-|xox[baprs]-|sk_(?:live|test)_|rk_(?:live|test)_|'
    r'sk-(?:proj-|svcacct-)?|hf_|npm_|pypi-|ya29\.)[a-zA-Z0-9_-]{12,}'
    r'|(?:AKIA|ASIA)[A-Z0-9]{16}'
    r'|AIza[a-zA-Z0-9_-]{35}'
    r')(?![\w-])'
    rf'|(?i:\bBearer)[ \t]+(?:{BASE64_PART}\.){{2}}{BASE64_PART}(?![\w+/=-]|\.[\w+/-])'
    r'|(?i:https?://hooks\.slack(?:-gov)?\.com/services/)'
    r'[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+'
    r'|(?i:https?://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/)'
    r'\d+/[A-Za-z0-9_-]+'
)
PRIVATE_KEY_HEADER = re.compile(r'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----')


def has_email_address(text):
    for match in EMAIL_ADDRESS.finditer(text):
        domain = match['domain'].lower()
        if not any(domain == example or domain.endswith('.'+example) for example in EXAMPLE_DOMAINS):
            return True
    return False


def private_ipv4(match):
    """Recognize the three private IPv4 ranges, including padded octets."""
    first, second, _, _ = map(int, match[0].split('.'))
    return first == 10 or first == 172 and 16 <= second <= 31 or first == 192 and second == 168


def ipv6_addresses(text):
    for match in IPV6_CANDIDATE.finditer(text):
        address = match[0].rstrip('.')
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            continue
        yield address
