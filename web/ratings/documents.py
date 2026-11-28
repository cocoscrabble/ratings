"""Serialization and change detection shared by the machine-facing documents.

``coco.roster/1`` and ``coco.ratings/1`` are both polled by Baxter on a timer,
and both change only when an admin edits a player or a deploy rebuilds the
projection. So each carries an ETag, and an unchanged poll is a 304 with no
body. The tag is computed over the document *without* ``generated_at``, which
is the one field that changes on every request.
"""

import hashlib
import json


def serialize(doc: dict) -> str:
    """The one serializer for these documents, so a download and the endpoint
    can never format the same document differently."""
    return json.dumps(doc, indent=2, ensure_ascii=False)


def etag(doc: dict) -> str:
    """A strong ETag (quoted) for ``doc``, ignoring ``generated_at``."""
    content = {k: v for k, v in doc.items() if k != "generated_at"}
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    return f'"{digest[:32]}"'
