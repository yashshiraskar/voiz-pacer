"""Logging configuration with DPDP Act 2023 PII redaction."""
import logging
import os
import re
import sys

PHONE_RE = re.compile(r"(?<!\d)[6-9]\d{9}(?!\d)")
KEYED_PII_RE = re.compile(r"(name|phone|due)=([^\s]+(?:\s+[^\s=]+)*?)(?=\s+[a-z_]+=|$)")


class PIIRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        msg = PHONE_RE.sub("[REDACTED_PHONE]", msg)
        msg = KEYED_PII_RE.sub(r"\1=[REDACTED]", msg)
        record.msg = msg
        record.args = ()
        return True


def setup_logging(path: str = "logs/pacer.log", to_stdout: bool = False) -> logging.Logger:
    logger = logging.getLogger("pacer")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    pii_filter = PIIRedactingFilter()

    if path:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fh = logging.FileHandler(path, mode="w")
        fh.setFormatter(formatter)
        fh.addFilter(pii_filter)
        logger.addHandler(fh)

    if to_stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(formatter)
        sh.addFilter(pii_filter)
        logger.addHandler(sh)

    logger.propagate = False
    return logger