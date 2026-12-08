"""
redact.py - remove credentials from anything SafeGate prints or writes to a log.

Same rules as the tunnel: authorization/cookie headers, Bearer/Basic values,
token/password JSON fields, and EVERY URL query value or form value
(whatever the key is called). The key names and the path stay visible.
"""
import re

# any header whose NAME looks like a credential: Authorization, Cookie, X-Auth-Token, X-Api-Key, ...
SECRET_HEADER = re.compile(r"^\s*([A-Za-z0-9-]*(?:auth|token|secret|key|cookie|session|password|credential)[A-Za-z0-9-]*)\s*:", re.I)
SECRET_VALUE = re.compile(r"(?i)\b(bearer|basic)\s+[^\s\"',;]+"
                          r'|("(?:[^"\\]|\\.)*?(?:token|secret|password|passwd|api_?key|auth|credential|session)(?:[^"\\]|\\.)*"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I)
QUERY_VALUE = re.compile(r"([?&][^=&#\s]*=)[^&#\s]*")
FORM_LINE = re.compile(r"^[^=&\s]+=[^&\s]*(?:&[^=&\s]+=[^&\s]*)*$")


def line(text):
    """One line with every credential replaced by <hidden>."""
    m = SECRET_HEADER.match(text)
    if m:
        return f"{m.group(1)}: <hidden>"
    if FORM_LINE.match(text):
        text = QUERY_VALUE.sub(r"\1<hidden>", "&" + text)[1:]
    text = QUERY_VALUE.sub(r"\1<hidden>", text)
    return SECRET_VALUE.sub(lambda v: f"{v.group(1)} <hidden>" if v.group(1) else f'{v.group(2)}"<hidden>"', text)


def text(value):
    """A whole message (any number of lines, CRLF or LF). A JSON key and its value may sit on
    different lines, so values are hidden on the whole text first, then line by line."""
    whole = SECRET_VALUE.sub(lambda v: f"{v.group(1)} <hidden>" if v.group(1) else f'{v.group(2)}"<hidden>"',
                             str(value))
    return "\n".join(line(x) for x in re.split(r"\r?\n", whole))
