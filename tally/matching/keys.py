import re

_NON_ALNUM = re.compile(r"[^A-Z0-9]+")
_TOKEN = re.compile(r"[A-Z0-9]{6,}")


def norm_ref(ref: str | None) -> str | None:
    """Banks and gateways disagree on case, spacing and separators in references."""
    if not ref:
        return None
    cleaned = _NON_ALNUM.sub("", ref.upper())
    return cleaned or None


def narration_keys(text: str) -> set[str]:
    """Reference-like tokens inside free-text narration ('NEFT/SETL9F2K1/RAZORPAY')."""
    return set(_TOKEN.findall(text.upper()))


def norm_text(text: str) -> str:
    return " ".join(_NON_ALNUM.sub(" ", text.upper()).split())
