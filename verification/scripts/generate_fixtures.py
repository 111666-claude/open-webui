#!/usr/bin/env python3
"""Generate page-number-marker PDFs and recorded Mistral OCR responses.

This is a verification-only fixture generator (not part of the Open WebUI
runtime). It produces:

* ``marker_<N>_pages.pdf`` for N in {10, 31, 61, 128} — every page carries a
  unique, extractable ``PAGE-###`` marker plus a drawn figure;
* ``recorded/ocr_<N>_from_p<first>.json`` — one recorded OCR response per
  30-page (or smaller tail) batch, using *batch-local* page indices and
  batch-local image ids (``img-<local>``) so cross-batch id collisions are
  exercised exactly like the real Azure/Mistral endpoint;
* ``manifest.json`` — the expected batch plan used by the acceptance checks.

Usage:
    python3 generate_fixtures.py --fixture-dir <pdf-dir> --records-dir <json-dir>
"""

from __future__ import annotations

import argparse
import json
import os

import fitz  # PyMuPDF, used only by the fixture generator


BATCH_LIMIT = 30
DOC_SIZES = (10, 31, 61, 128)


def build_marker_pdf(path: str, total_pages: int) -> None:
    doc = fitz.open()
    for page_number in range(1, total_pages + 1):
        page = doc.new_page(width=595, height=842)  # A4 portrait
        page.insert_text(
            (72, 130),
            f'PAGE-{page_number:03d}',
            fontsize=40,
            fontname='helv',
            color=(0.0, 0.0, 0.0),
        )
        page.insert_text(
            (72, 175),
            'MISTRAL OCR BATCH VERIFICATION MARKER',
            fontsize=15,
            fontname='helv',
            color=(0.1, 0.1, 0.1),
        )
        page.insert_text(
            (72, 205),
            f'document_total={total_pages} page_number={page_number}',
            fontsize=13,
            fontname='helv',
            color=(0.1, 0.1, 0.1),
        )

        # A drawn figure region that the simulated OCR response references as
        # an extracted image (the recording below mirrors this per-page figure).
        figure = fitz.Rect(72, 270, 523, 600)
        page.draw_rect(figure, color=(0.15, 0.35, 0.75), width=2)
        page.draw_rect(fitz.Rect(92, 290, 503, 580), color=(0.15, 0.35, 0.75), width=1)
        page.insert_text(
            (100, 340),
            f'FIGURE-PAGE-{page_number:03d}',
            fontsize=22,
            fontname='helv',
            color=(0.15, 0.35, 0.75),
        )
        page.insert_text(
            (100, 380),
            'recorded OCR markdown references img-<local>.jpeg',
            fontsize=12,
            fontname='helv',
            color=(0.25, 0.25, 0.25),
        )
        page.insert_text(
            (72, 805),
            f'Marker page {page_number} of {total_pages}',
            fontsize=10,
            fontname='helv',
            color=(0.4, 0.4, 0.4),
        )

    doc.save(path, garbage=3, deflate=True)
    doc.close()


def batch_ranges(total_pages: int, limit: int = BATCH_LIMIT) -> list[tuple[int, int]]:
    return [(start, min(start + limit, total_pages)) for start in range(0, total_pages, limit)]


def build_recorded_response(total_pages: int, start: int, end: int) -> dict:
    """Recorded OCR response for the batch covering global 0-based [start, end).

    ``index`` and image ids are local to the batch PDF (the real API behaviour
    for a split upload), which is what forces the loader to remap page numbers
    and qualify image references.
    """
    pages = []
    for local_index, global_index in enumerate(range(start, end)):
        page_number = global_index + 1
        image_id = f'img-{local_index}.jpeg'
        markdown = (
            f'# Marker page {page_number} of {total_pages}\n\n'
            f'MISTRAL_PAGE_MARKER PAGE-{page_number:03d} '
            f'(global page {page_number}/{total_pages}, batch-local index {local_index})\n\n'
            f'![figure]({image_id})\n'
        )
        pages.append(
            {
                'index': local_index,
                'markdown': markdown,
                'images': [
                    {
                        'id': image_id,
                        'width': 431,
                        'height': 330,
                        'format': 'jpeg',
                    }
                ],
            }
        )

    first_page = start + 1
    return {
        'id': f'ocr-recorded-{total_pages}p-from-p{first_page:03d}',
        'object': 'ocr',
        'model': 'mistral-ocr-latest',
        'pages': pages,
        'usage_info': {
            'pages_processed': end - start,
            'doc_size_bytes': 0,
        },
        '_recording': {
            'document_total_pages': total_pages,
            'batch_global_start_1based': first_page,
            'batch_global_end_1based': end,
            'batch_page_count': end - start,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--fixture-dir', required=True)
    parser.add_argument('--records-dir', required=True)
    args = parser.parse_args()

    os.makedirs(args.fixture_dir, exist_ok=True)
    os.makedirs(args.records_dir, exist_ok=True)

    manifest = {'batch_limit': BATCH_LIMIT, 'documents': {}}

    for total in DOC_SIZES:
        pdf_name = f'marker_{total}_pages.pdf'
        pdf_path = os.path.join(args.fixture_dir, pdf_name)
        build_marker_pdf(pdf_path, total)

        batches = []
        for start, end in batch_ranges(total):
            first_page = start + 1
            record_name = f'ocr_{total}_from_p{first_page:03d}.json'
            record_path = os.path.join(args.records_dir, record_name)
            response = build_recorded_response(total, start, end)
            with open(record_path, 'w', encoding='utf-8') as handle:
                json.dump(response, handle, ensure_ascii=False, indent=2)

            batches.append(
                {
                    'start_0based': start,
                    'end_0based': end,
                    'first_page_1based': first_page,
                    'last_page_1based': end,
                    'page_count': end - start,
                    'recorded_response': record_name,
                }
            )

        manifest['documents'][str(total)] = {
            'pdf': pdf_name,
            'pdf_path': pdf_path,
            'expected_batch_count': len(batches),
            'expected_batch_sizes': [b['page_count'] for b in batches],
            'batches': batches,
        }
        print(f'generated {pdf_name} ({total} pages) -> {len(batches)} batches: {[b["page_count"] for b in batches]}')

    manifest_path = os.path.join(args.records_dir, 'manifest.json')
    with open(manifest_path, 'w', encoding='utf-8') as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    print(f'wrote manifest: {manifest_path}')


if __name__ == '__main__':
    main()
