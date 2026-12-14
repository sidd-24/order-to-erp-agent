"""Turns incoming e-mails (.eml, with PDF attachments), PDFs and plain text into one text document."""
import hashlib
import io
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path

from pypdf import PdfReader

from intake.models import IncomingDocument


def pdf_text(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join(page.extract_text() or "" for page in reader.pages).strip()


def from_eml(data: bytes, source_name: str = "email.eml") -> IncomingDocument:
    message = BytesParser(policy=policy.default).parsebytes(data)
    body = message.get_body(preferencelist=("plain", "html"))
    parts = [body.get_content().strip()] if body else []
    for attachment in message.iter_attachments():
        if attachment.get_content_type() == "application/pdf":
            parts.append(f"--- Attachment: {attachment.get_filename()} ---\n{pdf_text(attachment.get_content())}")
    return IncomingDocument(
        sender=parseaddr(message.get("From", ""))[1] or None,
        subject=message.get("Subject"),
        text="\n\n".join(parts),
        source_name=source_name,
    )


def load(name: str, data: bytes, sender: str | None = None) -> IncomingDocument:
    suffix = Path(name).suffix.lower()
    if suffix == ".eml":
        return from_eml(data, name)
    if suffix == ".pdf":
        return IncomingDocument(sender=sender, text=pdf_text(data), source_name=name)
    return IncomingDocument(sender=sender, text=data.decode("utf-8", errors="replace"), source_name=name)


def fingerprint(document: IncomingDocument) -> str:
    """Stable hash of sender + content, stored with each ERP document for traceability."""
    return hashlib.sha256(f"{document.sender}\n{document.text}".encode()).hexdigest()
