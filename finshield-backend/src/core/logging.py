import logging
import re

# VPA such as alice@bank -> keep first 2 chars of the local part.
_VPA_RE = re.compile(r"\b([A-Za-z0-9._-]{2})[A-Za-z0-9._-]*@([A-Za-z][A-Za-z0-9]+)\b")
# Card (16 digits), Aadhaar (12 digits spaced), PAN (5L4D1L), Indian phone numbers.
_CARD_RE = re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b")
_AADHAAR_RE = re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b")
_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+91[\-\s]?|0)?[6-9]\d{9}(?!\d)")

# OTP / token / nonce / secret style key=value or "key": "value" pairs.
_SECRET_RE = re.compile(
    r"""(?P<key>["']?(?:simulated_otp|otp_code|otp|resolution_token|token|nonce|secret)["']?\s*[:=]\s*)(?P<q>["']?)[^\s,"'}]+(?P=q)""",
    re.IGNORECASE,
)


def mask_pii(text: str) -> str:
    """Mask VPAs, cards, Aadhaar, PAN, phones, and OTP/token/nonce values in free text."""
    text = _SECRET_RE.sub(lambda m: f"{m['key']}{m['q']}***{m['q']}", text)
    text = _CARD_RE.sub("[CARD_REDACTED]", text)
    text = _AADHAAR_RE.sub("[AADHAAR_REDACTED]", text)
    text = _PAN_RE.sub("[PAN_REDACTED]", text)
    text = _VPA_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", text)
    text = _PHONE_RE.sub("[PHONE_REDACTED]", text)
    return text


def mask_vpa(vpa: str) -> str:
    """Mask a VPA for safe storage/display in logs and API responses."""
    if "@" not in vpa:
        return "[VPA_REDACTED]"
    local, psp = vpa.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{psp}"


class PiiMaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = mask_pii(record.getMessage())
        record.args = None
        return True


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(PiiMaskingFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
