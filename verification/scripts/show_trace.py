#!/usr/bin/env python3
"""Print a human-readable trace of the 31/61-page batching verification.

Shows the exact batch request sequence (split filenames, page counts and the
PAGE markers each uploaded batch carries), the OCR batch order, the merged
marker sequence, and a sample merged tail page with qualified image refs.

Output is written to ``verification/trace-31-61.txt`` and stdout.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / 'backend' / 'tests'))

import mistral_ocr_batching_harness as h  # noqa: E402


def trace_document(total: int, out: list[str]) -> None:
    out.append('=' * 78)
    out.append(f'DOCUMENT marker_{total}_pages.pdf ({total} pages, batch limit 30)')
    out.append('=' * 78)

    loader = h.make_loader(h.pdf_fixture(total))
    transport = h.FakeMistralTransport(h.MISTRAL, document_total=total)
    with transport:
        docs, error = h.publish_boundary(lambda: loader.load())

    if error is not None:
        out.append(f'LOAD RAISED: {type(error).__name__}: {error}')
        return

    out.append('')
    out.append('Uploaded batch PDFs (one /files request per batch):')
    for i, upload in enumerate(transport.uploads, 1):
        out.append(
            f'  batch {i}: {upload.filename}  pages={upload.page_count}  '
            f'markers={upload.markers[0]}..{upload.markers[-1]}  bytes={upload.bytes_len}'
        )

    out.append('')
    out.append('OCR requests (POST /ocr) in submission order:')
    for attempt in transport.ocr_attempts:
        out.append(
            f'  call {attempt.seq}: transport={attempt.transport} '
            f'first_original_page=PAGE-{attempt.first_marker:03d} http={attempt.response_status}'
        )

    out.append('')
    out.append(f'Remote deletes: {len(transport.deletes)} ({transport.deletes})')

    sequence = h.marker_sequence(docs)  # type: ignore[arg-type]
    out.append('')
    out.append(f'Merged Documents: {len(docs)}')  # type: ignore[arg-type]
    out.append(f'Marker sequence in merged order: {sequence[:8]} ... {sequence[-8:]}')
    out.append(f'  strictly 1..{total} once each: {sequence == list(range(1, total + 1))}')
    refs = h.qualified_image_refs(docs)  # type: ignore[arg-type]
    out.append(f'Qualified image references: {len(refs)} total, {len(set(refs))} unique')
    out.append(f'  first ref: {refs[0]}')
    out.append(f'  last  ref: {refs[-1]}')
    out.append(f'  bare colliding refs remaining: {len(h.bare_image_refs(docs))}')  # type: ignore[arg-type]

    tail_index = total - 1
    tail_doc = docs[tail_index]  # type: ignore[index]
    out.append('')
    out.append(
        f'Sample merged last page (metadata page={tail_doc.metadata["page"]}, '
        f'page_label={tail_doc.metadata["page_label"]}, total_pages={tail_doc.metadata["total_pages"]}):'
    )
    for line in tail_doc.page_content.splitlines():
        out.append(f'  | {line}')
    out.append('')


def main() -> int:
    logging.getLogger('open_webui.retrieval.loaders.mistral').setLevel(logging.CRITICAL)
    out: list[str] = []
    trace_document(31, out)
    trace_document(61, out)
    trace_document(128, out)
    text = '\n'.join(out) + '\n'
    target = REPO_ROOT / 'verification' / 'trace-31-61.txt'
    target.write_text(text, encoding='utf-8')
    print(text)
    print(f'trace written to {target}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
