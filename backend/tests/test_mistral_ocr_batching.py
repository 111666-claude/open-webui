"""Acceptance tests for Mistral OCR page-batched extraction.

These tests replay recorded Azure/Mistral OCR responses against generated
31/61/128-page page-number-marker PDFs via the shared harness in
``mistral_ocr_batching_harness.py`` (the real loader code is exercised with a
fake ``requests`` transport — no network).

Run in the project environment::

    pytest backend/tests/test_mistral_ocr_batching.py -v

In a bare interpreter (requests + pypdf + pytest only) the harness imports the
real loader with lightweight stubs for the heavy Open WebUI imports.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mistral_ocr_batching_harness import (  # noqa: E402
    MISTRAL,
    scenario_failure_rollback,
    scenario_happy_path,
    scenario_remerge_idempotent,
    scenario_retry_no_duplicates,
    scenario_small_pdf_single_request,
)


def _assert_report(report) -> None:
    failed_checks = [check for check in report.checks if not check.ok]
    assert not failed_checks, report.failure_summary()


def test_page_ranges_partition_without_overlap_or_gap() -> None:
    ranges = MISTRAL.iter_pdf_page_ranges(128, 30)
    assert [start for start, _end in ranges] == [0, 30, 60, 90, 120]
    assert [end for _start, end in ranges] == [30, 60, 90, 120, 128]
    covered = [page for start, end in ranges for page in range(start, end)]
    assert covered == list(range(128))


def test_qualified_image_refs_are_page_unique_and_external_untouched() -> None:
    markdown = '![a](img-0.jpeg) [link](https://example.com/a.png) ![abs](/abs/img.png)'
    rewritten_page_1, _ = MISTRAL.qualify_page_image_refs(markdown, 0)
    rewritten_page_31, _ = MISTRAL.qualify_page_image_refs(markdown, 30)
    assert 'page-0001-img-0.jpeg' in rewritten_page_1
    assert 'page-0031-img-0.jpeg' in rewritten_page_31
    assert 'https://example.com/a.png' in rewritten_page_1
    assert '/abs/img.png' in rewritten_page_1


def test_31_page_pdf_submits_two_batches_and_merges_in_order() -> None:
    _assert_report(scenario_happy_path(31))


def test_61_page_pdf_submits_three_batches_and_merges_in_order() -> None:
    _assert_report(scenario_happy_path(61))


def test_128_page_pdf_submits_five_batches() -> None:
    _assert_report(scenario_happy_path(128))


def test_31_page_base64_mode_batches_data_urls() -> None:
    _assert_report(scenario_happy_path(31, use_base64=True))


def test_10_page_pdf_keeps_original_single_request_path() -> None:
    _assert_report(scenario_small_pdf_single_request())


@pytest.mark.parametrize('total_pages,failing_first_marker', [(61, 61), (31, 31)])
def test_batch_failure_raises_and_publishes_nothing(total_pages, failing_first_marker) -> None:
    _assert_report(scenario_failure_rollback(total_pages, failing_first_marker=failing_first_marker))


def test_transient_batch_failure_retry_does_not_duplicate_pages() -> None:
    _assert_report(scenario_retry_no_duplicates(61))


@pytest.mark.parametrize('total_pages,batch_start', [(61, 30), (31, 30)])
def test_remerging_a_batch_is_idempotent(total_pages, batch_start) -> None:
    _assert_report(scenario_remerge_idempotent(total_pages, batch_start=batch_start))
