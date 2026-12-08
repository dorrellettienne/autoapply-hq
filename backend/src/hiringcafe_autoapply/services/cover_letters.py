"""Connect registered, quality-checked writing to a version-bound manual attachment."""

import hashlib
from pathlib import Path

from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .materials import write_pdf


def pdf_attachment(settings, app, field, text):
    digest = fingerprint([app.id, app.materials_version, field["id"], text])
    folder = settings.orchestration_directory / "cover-letter-attachments"
    if folder.is_symlink():
        raise QueueError("Cover-letter attachment folder cannot be a symlink")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (digest + ".pdf")
    if path.is_symlink():
        raise QueueError("Cover-letter attachment cannot be a symlink")
    # Render every read to verify both existing bytes and the current writing.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="autoapply-letter-") as temporary:
        rendered = Path(temporary) / "letter.pdf"
        write_pdf(rendered, text, cv=False, invariant=True)
        content = rendered.read_bytes()
    if path.exists():
        if path.read_bytes() != content:
            raise QueueError("Registered cover-letter attachment bytes changed")
    else:
        with path.open("xb") as output:
            output.write(content)
    return {
        "path": str(path.resolve()),
        "sha256": hashlib.sha256(content).hexdigest(),
        "text_fingerprint": fingerprint(text),
    }


def attachments(queue, app, job, observation, settings=None):
    if not app.materials_version or not observation or not job:
        return {}
    fields = [
        f
        for f in observation["fields"]
        if f["category"] == "cover_letter"
        and f["type"] == "file"
        and f["requirement"] == "required"
    ]
    if not fields:
        return {}
    from ..config import Settings
    from .local_hq import screening_suggestions

    settings = settings or Settings()
    suggestions = screening_suggestions(queue, settings, app, job, observation)
    result = {}
    for field in fields:
        text = suggestions.get(field["id"])
        accepts = field.get("accept", "").casefold()
        if text and (not accepts or ".pdf" in accepts or "application/pdf" in accepts):
            result[field["id"]] = pdf_attachment(settings, app, field, text)
    return result
