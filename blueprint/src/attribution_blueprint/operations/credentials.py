# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Detect credential-like text: passwords, tokens, keys and URL user information."""

import re
from urllib.parse import unquote

# Every pattern below reads its input in linear time: a pattern that scans ahead from where it starts also limits
# where it can start, or stops its scan where the next possible start begins, so no stretch of text is read again for
# each position in it. Where a pattern can, it starts with literal text, which the regex engine finds quickly, and
# checks what comes before that text with a lookbehind after it.
#
# Words that end the name of a secret, such as password in DB_PASSWORD, "access_token" or sasl.password. pass and auth
# count only when no letter comes before them, so bypass and oauth do not. They also do not count when a colon joins
# them to more text with no whitespace, quote or backslash between, as in an identifier such as kafka:v1:auth:42 or an
# image such as team/auth:v2.
_NOT_JOINED_BY_A_COLON = r"(?!:[^\s\"'\\])"
_SECRET_WORDS = (
    r"password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|secret[_-]?key|account[_-]?key"
    r"|private[_-]?key|credentials?|session[_-]?id|signature|sig"
    r"|pass(?<![A-Za-z]pass)" + _NOT_JOINED_BY_A_COLON + r"|auth(?<![A-Za-z]auth)" + _NOT_JOINED_BY_A_COLON
)
# The end of a secret's name. What comes before it in the name does not matter, so it is not part of the match.
_SECRET_NAME = r"(?:" + _SECRET_WORDS + r")"
_AUTH_HEADER = r"(?<![A-Za-z0-9_-])(?:proxy-)?authorization"
# Between a name and its value: the name's closing quote, which JSON inside a JSON string escapes, then : or =.
_SEPARATOR = r"\\?[\"']?\s*[:=]\s*"
# A secret's value: at least two characters, after an optional opening quote, which may be escaped.
_SECRET_VALUE = r"\\?[\"']?[^\s,;&'\"}\])]{2,}"
# A bearer or basic credential: 8+ token characters including a digit or symbol,
# so prose such as "Basic authentication failed" is left alone.
_AUTH_TOKEN = r"(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{8,}"
# A scheme is read from the start of its run of scheme characters, which may hold text glued to it, as in 0-https://,
# so each run is read once.
_SCHEME = r"(?<![A-Za-z0-9+.-])[A-Za-z0-9+.-]++://"
# What is read after a scheme: up to the first @, past the authority, so an @ that a password with an unencoded /
# pushed into the path is still found. It stops at the next ://, where that scheme's own scan starts.
_AFTER_SCHEME = r"(?:[^\s@:]|:(?!//))*+@"
# The host after user:password@ without a scheme: a domain, an IPv4 address, localhost, or a name with a port.
_HOST_AFTER_AT = (
    r"(?:[A-Za-z0-9.-]+\.[A-Za-z]{2,}|[0-9]{1,3}(?:\.[0-9]{1,3}){3}|localhost\b|[A-Za-z0-9-]+:[0-9]{1,5}\b)"
)
# User info without a scheme: user:password@host. The user name starts with a letter or _, so a time such as 08:00:00 is
# not taken for one. The password may contain : and @, so it runs to the last @ before a host. The pattern starts only
# at the beginning of a whitespace-separated token, and its atomic group commits to the token's first user name, so each
# token is read once however many colons it holds.
_SCHEMELESS_USERINFO = r"(?<!\S)(?>\S*?(?<![\w/@:.%+-])[A-Za-z_][A-Za-z0-9._%+-]*:)\S*@(?=" + _HOST_AFTER_AT + ")"
# User info without a scheme whose user name starts with any user-name character, such as a digit, and whose
# password holds neither : nor @. A time such as 08:00:00 has another colon where this needs an @. The pattern starts
# only at the beginning of a run of user-name characters, and each of its scans stops at the next : or @.
_SCHEMELESS_USERINFO_ANY_USER = r"(?<![\w/@:.%+-])[A-Za-z0-9._%+-]++:[^\s@:]++@(?=" + _HOST_AFTER_AT + ")"
_PRIVATE_KEY = r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
# A key whose prefix a lowercase Kubernetes name can also start with must start a run of token characters, so its
# lookaheads read each run once, and must contain an uppercase letter, which such a name never does.
_HAS_UPPERCASE = r"(?=[A-Za-z0-9_-]*?[A-Z])"
_HAS_DIGIT = r"(?=[A-Za-z0-9_-]*?[0-9])"
_TOKEN_SHAPES = (
    r"gh[pousr]_(?<!\wgh[pousr]_)[A-Za-z0-9]{20,}",
    r"github_pat_(?<!\wgithub_pat_)[A-Za-z0-9_]{20,}",
    # A GitLab token has only 20 characters, which lack a digit about 3 times in 100, so it needs no digit.
    r"glpat-(?<![A-Za-z0-9_-]glpat-)" + _HAS_UPPERCASE + r"[A-Za-z0-9_-]{20,}",
    r"A[KS]IA(?<!\wA[KS]IA)[A-Z0-9]{16}\b",
    r"AIza(?<!\wAIza)[0-9A-Za-z_-]{30,}",
    r"hf_(?<!\whf_)[A-Za-z0-9]{20,}",
    r"npm_(?<!\wnpm_)[A-Za-z0-9]{30,}",
    r"nvapi-(?<![A-Za-z0-9_-]nvapi-)" + _HAS_UPPERCASE + _HAS_DIGIT + r"[A-Za-z0-9_-]{20,}",
    r"sk-(?<![A-Za-z0-9_-]sk-)" + _HAS_UPPERCASE + _HAS_DIGIT + r"[A-Za-z0-9_-]{20,}",
    # Some services issue sk- keys of lowercase hexadecimal digits only. They have exactly 32 or 64, which a name
    # rarely does, so a name that only starts like one is not taken for a key.
    r"sk-(?<![A-Za-z0-9_-]sk-)(?:or-v1-)?[0-9a-f]{32}(?:[0-9a-f]{32})?(?![A-Za-z0-9_-])",
    # A Slack token has a numeric ID after its prefix.
    r"xox[abprs]-(?<!\wxox[abprs]-)[0-9]+-[A-Za-z0-9-]{8,}",
    r"hooks\.slack\.com/services/[A-Za-z0-9/_-]+",
    # A JSON web token: three base64url segments, the first an encoded {".
    r"eyJ(?<![A-Za-z0-9_-]eyJ)[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]{5,}",
    # A base64-encoded PEM block, as in a kubeconfig: LS0tLS1CRUdJTi encodes -----BEGIN. An encoded certificate
    # matches too; no record needs one.
    r"LS0tLS1CRUdJTi",
)
# Command-line arguments, alone or quoted in a list as an error that shows a command prints them: a flag that ends
# with a secret word, such as --password X or --api-key X, and -u or --user with user:password. A flag starts with a -
# that follows no letter, digit, _ or -.
_ARGUMENT_SEPARATOR = r"(?:[\"'],\s*|\s+)"
_SECRET_FLAG = r"-(?<![\w-]-)[A-Za-z0-9_-]*?" + _SECRET_NAME + _ARGUMENT_SEPARATOR
_USER_FLAG = r"-(?<![\w-]-)(?:u|-user)(?:" + _ARGUMENT_SEPARATOR + "|=)"
# The user name after a user flag. Its scan stops at a - where another flag could start, so in text such as
# -u=-u=... each flag reads only as far as the next one.
_FLAG_USER_NAME = r"(?:[^\s:'\"-]|(?<=[\w-])-)*+"

_CREDENTIAL_PATTERNS = (
    re.compile(_PRIVATE_KEY),
    re.compile(_SCHEME + _AFTER_SCHEME),
    re.compile(_SCHEMELESS_USERINFO),
    re.compile(_SCHEMELESS_USERINFO_ANY_USER),
    re.compile(r"(?i)" + _AUTH_HEADER + _SEPARATOR + _SECRET_VALUE),
    re.compile(r"(?i)\b(?:bearer|basic)\s+" + _AUTH_TOKEN),
    re.compile(r"(?i)" + _SECRET_NAME + _SEPARATOR + _SECRET_VALUE),
    re.compile(r"(?i)" + _SECRET_FLAG + _SECRET_VALUE),
    re.compile(_USER_FLAG + r"[\"']?" + _FLAG_USER_NAME + r":[^\s'\"]{2,}"),
    *(re.compile(shape) for shape in _TOKEN_SHAPES),
)


def contains_credential(text: str) -> bool:
    """Return True if ``text``, as it is or with its %-escapes decoded, holds credential-like text."""
    if any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS):
        return True
    # A credential whose separators are URL-encoded, such as password%3D..., shows once the text is decoded.
    decoded = unquote(text)
    return decoded != text and any(pattern.search(decoded) for pattern in _CREDENTIAL_PATTERNS)
