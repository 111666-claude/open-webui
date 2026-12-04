import base64
import logging
import os
import re
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from langchain_core.documents import Document
from open_webui.env import ENABLE_FORWARD_USER_INFO_HEADERS, GLOBAL_LOG_LEVEL
from open_webui.utils.headers import include_user_info_headers

logging.basicConfig(stream=sys.stdout, level=GLOBAL_LOG_LEVEL)
log = logging.getLogger(__name__)


# The hosted/Azure Mistral OCR endpoint rejects an OCR request whose PDF
# contains more than 30 pages (HTTP 400 page-limit error). Larger PDFs are
# split into disjoint page-range PDFs of at most this many pages and submitted
# as separate batches; batch results are merged back by original page number.
MISTRAL_OCR_MAX_PAGES_PER_BATCH = 30


class MistralOCRBatchError(RuntimeError):
    """Raised when a batched OCR run cannot produce a complete, mergeable result.

    The ingestion pipeline treats a raised loader error as a failed file
    (status='failed', no stored content and no vector chunks), so a single
    failed or incomplete batch never publishes a seemingly complete partial
    knowledge base.
    """


def iter_pdf_page_ranges(total_pages: int, batch_size: int) -> List[Tuple[int, int]]:
    """Return disjoint, cover-all ``[start, end)`` 0-based page ranges.

    The ranges never overlap and together cover every page exactly once, which
    is the structural guarantee that retries/re-merges cannot duplicate pages.
    """
    if not isinstance(batch_size, int) or batch_size <= 0:
        raise ValueError('batch_size must be a positive integer')
    if total_pages <= 0:
        return []
    return [(start, min(start + batch_size, total_pages)) for start in range(0, total_pages, batch_size)]


# Markdown image/link destinations: ``![alt](dest)`` / ``[alt](dest "title")``.
_MARKDOWN_DEST_RE = re.compile(r'(!?\[[^\]]*\]\()([^)\s]+)([^)]*\))')
_HTML_IMG_SRC_RE = re.compile(r'(<img\b[^>]*\bsrc\s*=\s*["\'])([^"\']+)(["\'])', re.IGNORECASE)
_UNSAFE_REF_CHARS_RE = re.compile(r'[^A-Za-z0-9._-]+')


def _qualified_image_ref(dest: str, global_page: int, mapping: Dict[str, str]) -> str:
    """Map a per-batch relative image reference to a page-qualified unique id.

    Every batch is a separate PDF, so OCR image ids restart at ``img-0`` in
    each batch and collide once batches are merged. References are renamed with
    the original 1-based page number (``page-0031-img-0.jpeg``); external,
    data-URI and absolute references are left untouched.
    """
    dest = dest.strip()
    if not dest or dest.startswith(('data:', 'http://', 'https://', 'mailto:', '#', '/')):
        return dest
    if dest not in mapping:
        safe_name = _UNSAFE_REF_CHARS_RE.sub('_', os.path.basename(dest)) or 'image'
        mapping[dest] = f'page-{global_page + 1:04d}-{safe_name}'
    return mapping[dest]


def qualify_page_image_refs(markdown: str, global_page: int) -> Tuple[str, Dict[str, str]]:
    """Rewrite all relative image references on one merged page to unique ids.

    Returns the rewritten markdown and the ``original_ref -> qualified_ref``
    mapping so the accompanying ``images`` metadata can be remapped as well.
    """
    mapping: Dict[str, str] = {}

    def _replace_markdown(match: re.Match) -> str:
        prefix, dest, suffix = match.group(1), match.group(2), match.group(3)
        return f'{prefix}{_qualified_image_ref(dest, global_page, mapping)}{suffix}'

    def _replace_html_img(match: re.Match) -> str:
        prefix, dest, suffix = match.group(1), match.group(2), match.group(3)
        return f'{prefix}{_qualified_image_ref(dest, global_page, mapping)}{suffix}'

    rewritten = _MARKDOWN_DEST_RE.sub(_replace_markdown, markdown)
    rewritten = _HTML_IMG_SRC_RE.sub(_replace_html_img, rewritten)
    return rewritten, mapping


class MistralLoader:
    """
    Enhanced Mistral OCR loader.
    Loads documents by processing them through the Mistral OCR API.

    Performance Optimizations:
    - Differentiated timeouts for different operations
    - Intelligent retry logic with exponential backoff
    - Enhanced error handling with retryable error classification
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        file_path: str,
        timeout: int = 300,  # 5 minutes default
        max_retries: int = 3,
        enable_debug_logging: bool = False,
        use_base64: bool = False,
        params: Optional[Dict[str, Any]] = None,
        user: Optional[Any] = None,
        max_pages_per_batch: int = MISTRAL_OCR_MAX_PAGES_PER_BATCH,
    ):
        """
        Initializes the loader with enhanced features.

        Args:
            api_key: Your Mistral API key.
            file_path: The local path to the PDF file to process.
            timeout: Request timeout in seconds.
            max_retries: Maximum number of retry attempts.
            enable_debug_logging: Enable detailed debug logs.
            use_base64: Send the document as a data URL instead of uploading it first.
            params: Extra fields merged into the OCR request, overriding the defaults (e.g. model).
            user: The requesting user, forwarded to Mistral via user-info headers
                when ENABLE_FORWARD_USER_INFO_HEADERS is enabled.
            max_pages_per_batch: Maximum PDF pages per OCR request. The hosted/Azure
                Mistral OCR service rejects requests over 30 pages; larger PDFs are
                split into disjoint batches of this size and merged by original page.
        """
        if not api_key:
            raise ValueError('API key cannot be empty.')
        if not os.path.exists(file_path):
            raise FileNotFoundError(f'File not found at {file_path}')
        if not isinstance(max_pages_per_batch, int) or max_pages_per_batch <= 0:
            raise ValueError('max_pages_per_batch must be a positive integer.')

        self.base_url = base_url.rstrip('/') if base_url else 'https://api.mistral.ai/v1'
        self.api_key = api_key
        self.file_path = file_path
        self.max_retries = max_retries
        self.max_pages_per_batch = max_pages_per_batch
        self.debug = enable_debug_logging
        self.use_base64 = use_base64
        self.params = params or {}
        self.user = user

        # Use separate timeouts for different operations.
        # This prevents long-running OCR operations from affecting quick operations
        # and improves user experience by failing fast on operations that should be quick
        self.upload_timeout = min(timeout, 120)  # Cap upload at 2 minutes - prevents hanging on large files
        self.url_timeout = 30  # URL requests should be fast - fail quickly if API is slow
        self.ocr_timeout = timeout  # OCR can take the full timeout - this is the heavy operation
        self.cleanup_timeout = 30  # Cleanup should be quick - don't hang on file deletion

        # Precompute file info to avoid repeated filesystem calls.
        # This avoids multiple os.path.basename() and os.path.getsize() calls during processing
        self.file_name = os.path.basename(file_path)
        self.file_size = os.path.getsize(file_path)

        # Include User-Agent for API tracking and debugging.
        self.headers = {
            'Authorization': f'Bearer {self.api_key}',
            'User-Agent': 'OpenWebUI-MistralLoader/2.0',  # Helps API provider track usage
        }
        if self.user is not None and ENABLE_FORWARD_USER_INFO_HEADERS:
            self.headers = include_user_info_headers(self.headers, self.user)

    def _debug_log(self, message: str, *args) -> None:
        """
        PERFORMANCE OPTIMIZATION: Conditional debug logging for performance.

        Only processes debug messages when debug mode is enabled, avoiding
        string formatting overhead in production environments.
        """
        if self.debug:
            log.debug(message, *args)

    def _handle_response(self, response: requests.Response) -> Dict[str, Any]:
        """Checks response status and returns JSON content."""
        try:
            response.raise_for_status()  # Raises HTTPError for bad responses (4xx or 5xx)
            # Handle potential empty responses for certain successful requests (e.g., DELETE)
            if response.status_code == 204 or not response.content:
                return {}  # Return empty dict if no content
            return response.json()
        except requests.exceptions.HTTPError as http_err:
            log.error(f'HTTP error occurred: {http_err} - Response: {response.text}')
            raise
        except requests.exceptions.RequestException as req_err:
            log.error(f'Request exception occurred: {req_err}')
            raise
        except ValueError as json_err:  # Includes JSONDecodeError
            log.error(f'JSON decode error: {json_err} - Response: {response.text}')
            raise  # Re-raise after logging

    def _is_retryable_error(self, error: Exception) -> bool:
        """
        ENHANCEMENT: Intelligent error classification for retry logic.

        Determines if an error is retryable based on its type and status code.
        This prevents wasting time retrying errors that will never succeed
        (like authentication errors) while ensuring transient errors are retried.

        Retryable errors:
        - Network connection errors (temporary network issues)
        - Timeouts (server might be temporarily overloaded)
        - Server errors (5xx status codes - server-side issues)
        - Rate limiting (429 status - temporary throttling)

        Non-retryable errors:
        - Authentication errors (401, 403 - won't fix with retry)
        - Bad request errors (400 - malformed request)
        - Not found errors (404 - resource doesn't exist)
        """
        if isinstance(error, requests.exceptions.ConnectionError):
            return True  # Network issues are usually temporary
        if isinstance(error, requests.exceptions.Timeout):
            return True  # Timeouts might resolve on retry
        if isinstance(error, requests.exceptions.HTTPError):
            # Only retry on server errors (5xx) or rate limits (429)
            if hasattr(error, 'response') and error.response is not None:
                status_code = error.response.status_code
                return status_code >= 500 or status_code == 429
            return False
        return False  # All other errors are non-retryable

    def _retry_request_sync(self, request_func, *args, **kwargs):
        """
        ENHANCEMENT: Synchronous retry logic with intelligent error classification.

        Uses exponential backoff with jitter to avoid thundering herd problems.
        The wait time increases exponentially but is capped at 30 seconds to
        prevent excessive delays. Only retries errors that are likely to succeed
        on subsequent attempts.
        """
        for attempt in range(self.max_retries):
            try:
                return request_func(*args, **kwargs)
            except Exception as e:
                if attempt == self.max_retries - 1 or not self._is_retryable_error(e):
                    raise

                # Cap exponential backoff between retries.
                # Prevents overwhelming the server while ensuring reasonable retry delays
                wait_time = min((2**attempt) + 0.5, 30)  # Cap at 30 seconds
                log.warning(
                    f'Retryable error (attempt {attempt + 1}/{self.max_retries}): {e}. Retrying in {wait_time}s...'
                )
                time.sleep(wait_time)

    def _upload_file(
        self,
        file_path: Optional[str] = None,
        file_name: Optional[str] = None,
    ) -> str:
        """
        PERFORMANCE OPTIMIZATION: Enhanced file upload with streaming consideration.

        Uploads a PDF (the original or one page-range batch) to Mistral for OCR
        processing. Uses context manager for file handling to ensure proper
        resource cleanup. Although streaming is not enabled for this endpoint,
        the file is opened in a context manager to minimize memory usage duration.
        """
        path = file_path or self.file_path
        name = file_name or self.file_name
        log.info('Uploading file to Mistral API: %s', name)
        url = f'{self.base_url}/files'

        def upload_request():
            # Limit the file handle's lifetime with a context manager.
            # This ensures the file is closed immediately after reading, reducing memory usage
            with open(path, 'rb') as f:
                files = {'file': (name, f, 'application/pdf')}
                data = {'purpose': 'ocr'}

                # NOTE: stream=False is required for this endpoint
                # The Mistral API doesn't support chunked uploads for this endpoint
                response = requests.post(
                    url,
                    headers=self.headers,
                    files=files,
                    data=data,
                    timeout=self.upload_timeout,  # Use specialized upload timeout
                    stream=False,  # Keep as False for this endpoint
                )

            return self._handle_response(response)

        try:
            response_data = self._retry_request_sync(upload_request)
            file_id = response_data.get('id')
            if not file_id:
                raise ValueError('File ID not found in upload response.')
            log.info('File uploaded successfully. File ID: %s', file_id)
            return file_id
        except Exception as e:
            log.error(f'Failed to upload file: {e}')
            raise

    def _get_signed_url(self, file_id: str) -> str:
        """Retrieves a temporary signed URL for the uploaded file."""
        log.info('Getting signed URL for file ID: %s', file_id)
        url = f'{self.base_url}/files/{file_id}/url'
        params = {'expiry': 1}
        signed_url_headers = {**self.headers, 'Accept': 'application/json'}

        def url_request():
            response = requests.get(url, headers=signed_url_headers, params=params, timeout=self.url_timeout)
            return self._handle_response(response)

        try:
            response_data = self._retry_request_sync(url_request)
            signed_url = response_data.get('url')
            if not signed_url:
                raise ValueError('Signed URL not found in response.')
            log.info('Signed URL received.')
            return signed_url
        except Exception as e:
            log.error(f'Failed to get signed URL: {e}')
            raise

    def _process_ocr(self, signed_url: str) -> Dict[str, Any]:
        """Sends the signed URL to the OCR endpoint for processing."""
        log.info('Processing OCR via Mistral API')
        url = f'{self.base_url}/ocr'
        ocr_headers = {
            **self.headers,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }
        payload = {
            'model': 'mistral-ocr-latest',
            'document': {
                'type': 'document_url',
                'document_url': signed_url,
            },
            'include_image_base64': False,
            **self.params,
        }

        def ocr_request():
            response = requests.post(url, headers=ocr_headers, json=payload, timeout=self.ocr_timeout)
            return self._handle_response(response)

        try:
            ocr_response = self._retry_request_sync(ocr_request)
            log.info('OCR processing done.')
            self._debug_log('OCR response: %s', ocr_response)
            return ocr_response
        except Exception as e:
            log.error(f'Failed during OCR processing: {e}')
            raise

    def _get_file_data_url(self, file_path: Optional[str] = None) -> str:
        path = file_path or self.file_path
        with open(path, 'rb') as f:
            encoded_file = base64.b64encode(f.read()).decode('utf-8')
        return f'data:application/pdf;base64,{encoded_file}'

    def _delete_file(self, file_id: str) -> None:
        """Deletes the file from Mistral storage."""
        log.info('Deleting uploaded file ID: %s', file_id)
        url = f'{self.base_url}/files/{file_id}'

        try:
            response = requests.delete(url, headers=self.headers, timeout=self.cleanup_timeout)
            delete_response = self._handle_response(response)
            log.info('File deleted successfully: %s', delete_response)
        except Exception as e:
            # Log error but don't necessarily halt execution if deletion fails
            log.error(f'Failed to delete file ID {file_id}: {e}')

    @staticmethod
    def _clean_page_markdown(page_content: Any) -> str:
        """Normalize an OCR page's markdown to stripped text."""
        if isinstance(page_content, str):
            return page_content.strip()
        return str(page_content).strip()

    def _get_pdf_page_count(self, file_path: Optional[str] = None) -> int:
        """Return the number of pages in the source PDF using pypdf."""
        from pypdf import PdfReader

        path = file_path or self.file_path
        reader = PdfReader(path)
        if reader.is_encrypted:
            # Most OCR-source PDFs are not encrypted; try the empty user password
            # so an encrypted-but-readable document still takes the batch path.
            try:
                reader.decrypt('')
            except Exception as decrypt_err:  # pragma: no cover - depends on PDF
                log.warning('Could not decrypt PDF %s for page counting: %s', path, decrypt_err)
        return len(reader.pages)

    def _iter_batch_pdf_paths(self, total_pages: int, work_dir: str):
        """Yield ``(start, end, batch_pdf_path, batch_name)`` for each page batch.

        Each yielded PDF contains exactly the original pages in ``[start, end)``
        and is written under ``work_dir``. The caller owns ``work_dir`` and
        removes it (and every batch PDF) when the run finishes.
        """
        from pypdf import PdfReader, PdfWriter

        reader = PdfReader(self.file_path)
        if reader.is_encrypted:
            try:
                reader.decrypt('')
            except Exception as decrypt_err:
                raise MistralOCRBatchError(
                    f'Cannot split encrypted PDF for batched OCR: {decrypt_err}'
                ) from decrypt_err

        source_stem = os.path.splitext(self.file_name)[0]
        for start, end in iter_pdf_page_ranges(total_pages, self.max_pages_per_batch):
            writer = PdfWriter()
            for page_index in range(start, end):
                writer.add_page(reader.pages[page_index])

            batch_name = f'{source_stem}_pages_{start + 1:04d}-{end:04d}.pdf'
            batch_path = os.path.join(work_dir, batch_name)
            with open(batch_path, 'wb') as batch_file:
                writer.write(batch_file)
            log.info(
                'Prepared OCR batch pages %s-%s (%s page(s), limit %s)',
                start + 1,
                end,
                end - start,
                self.max_pages_per_batch,
            )
            yield start, end, batch_path, batch_name

    def _run_ocr_on_pdf(self, pdf_path: str, pdf_name: str) -> Dict[str, Any]:
        """Run the upload -> signed URL -> OCR workflow for one PDF (whole or batch).

        The remote copy is always deleted best-effort, including when OCR fails.
        """
        file_id: Optional[str] = None
        try:
            file_id = self._upload_file(pdf_path, pdf_name)
            signed_url = self._get_signed_url(file_id)
            return self._process_ocr(signed_url)
        finally:
            if file_id:
                self._delete_file(file_id)

    def _run_ocr_batch(self, batch_path: str, batch_name: str) -> Dict[str, Any]:
        """Submit one page-range batch using the configured transport mode."""
        if self.use_base64:
            # Data-URL mode embeds the batch PDF directly; no remote file to clean up.
            return self._process_ocr(self._get_file_data_url(batch_path))
        return self._run_ocr_on_pdf(batch_path, batch_name)

    @staticmethod
    def _merge_batch_pages(
        merged_pages: Dict[int, Dict[str, Any]],
        batch_start: int,
        batch_end: int,
        pages_data: List[Dict[str, Any]],
    ) -> None:
        """Merge one batch's OCR pages into the global ``original_page -> page_data`` map.

        Batch page indices are 0-based within the submitted batch PDF and are
        remapped to the original document page numbers via ``batch_start``.
        Assignment is keyed by global page, so re-merging a retried batch can
        only overwrite the same page — it can never append a duplicate.
        """
        for page_data in pages_data or []:
            if not isinstance(page_data, dict):
                raise MistralOCRBatchError(
                    f'OCR batch pages {batch_start + 1}-{batch_end} returned a non-object page entry'
                )

            local_index = page_data.get('index')
            if local_index is None:
                raise MistralOCRBatchError(
                    f'OCR batch pages {batch_start + 1}-{batch_end} returned a page without an index'
                )
            try:
                local_index = int(local_index)
            except (TypeError, ValueError) as exc:
                raise MistralOCRBatchError(
                    f'OCR batch pages {batch_start + 1}-{batch_end} has a non-integer page index: {local_index!r}'
                ) from exc

            global_index = batch_start + local_index
            if not (batch_start <= global_index < batch_end):
                raise MistralOCRBatchError(
                    f'OCR page index {local_index} falls outside submitted batch range '
                    f'pages {batch_start + 1}-{batch_end} (mapped global page {global_index + 1}); '
                    'cannot merge by original page number'
                )

            merged_pages[global_index] = page_data

    def _build_merged_page_document(
        self,
        page_data: Dict[str, Any],
        global_index: int,
        total_pages: int,
    ) -> Optional[Document]:
        """Build one Document for a merged global page, qualifying image refs."""
        cleaned_content = self._clean_page_markdown(page_data.get('markdown'))
        if not cleaned_content:
            return None

        # Qualify per-batch image identifiers with the original page number so
        # image references from different batches stay unique and resolvable
        # after the pages are concatenated/merged.
        cleaned_content, ref_mapping = qualify_page_image_refs(cleaned_content, global_index)

        metadata: Dict[str, Any] = {
            'page': global_index,  # 0-based index in the original PDF
            'page_label': global_index + 1,  # 1-based original page label
            'total_pages': total_pages,
            'file_name': self.file_name,
            'file_size': self.file_size,
            'processing_engine': 'mistral-ocr',
            'content_length': len(cleaned_content),
            'ocr_batch_merged': True,
        }

        remapped_images = []
        for image in page_data.get('images') or []:
            if not isinstance(image, dict) or not image.get('id'):
                continue
            original_id = str(image['id'])
            qualified_id = ref_mapping.get(original_id)
            if qualified_id is None:
                qualified_id = ref_mapping.get(os.path.basename(original_id))
            if qualified_id is None:
                _, qualified_id = _qualified_image_ref(original_id, global_index, ref_mapping)
            remapped_images.append({**image, 'id': qualified_id, 'original_id': original_id})
        if remapped_images:
            metadata['ocr_images'] = remapped_images

        return Document(page_content=cleaned_content, metadata=metadata)

    def _load_batched(self, total_pages: int) -> List[Document]:
        """Split an oversized PDF into page batches, OCR each, and merge in order.

        All batches must succeed and cover every original page exactly once;
        otherwise ``MistralOCRBatchError`` is raised and no partial document
        list is returned to the ingestion pipeline.
        """
        merged_pages: Dict[int, Dict[str, Any]] = {}
        batch_count = len(iter_pdf_page_ranges(total_pages, self.max_pages_per_batch))
        completed_batches = 0

        with tempfile.TemporaryDirectory(prefix='mistral-ocr-batches-') as work_dir:
            for batch_start, batch_end, batch_path, batch_name in self._iter_batch_pdf_paths(total_pages, work_dir):
                log.info(
                    'Submitting Mistral OCR batch %s/%s for %s (original pages %s-%s)',
                    completed_batches + 1,
                    batch_count,
                    self.file_name,
                    batch_start + 1,
                    batch_end,
                )
                ocr_response = self._run_ocr_batch(batch_path, batch_name)
                self._debug_log('OCR batch response (pages %s-%s): %s', batch_start + 1, batch_end, ocr_response)

                pages_data = ocr_response.get('pages') or []
                if not pages_data:
                    raise MistralOCRBatchError(
                        f'Mistral OCR batch for original pages {batch_start + 1}-{batch_end} returned no pages; '
                        'aborting before any partial knowledge is published.'
                    )

                self._merge_batch_pages(merged_pages, batch_start, batch_end, pages_data)
                completed_batches += 1

        # Coverage validation against the ORIGINAL page count. Missing or
        # out-of-range pages mean the merged result is not the complete document.
        expected_pages = set(range(total_pages))
        received_pages = set(merged_pages)
        missing_pages = sorted(expected_pages - received_pages)
        unexpected_pages = sorted(received_pages - expected_pages)
        if missing_pages or unexpected_pages:
            raise MistralOCRBatchError(
                'Mistral OCR batch merge is incomplete for %s: missing original pages %s; '
                'unexpected pages %s. Refusing to publish a partial result.',
                self.file_name,
                [page + 1 for page in missing_pages],
                [page + 1 for page in unexpected_pages],
            )

        documents: List[Document] = []
        skipped_empty = 0
        for global_index in sorted(merged_pages):
            document = self._build_merged_page_document(merged_pages[global_index], global_index, total_pages)
            if document is None:
                skipped_empty += 1
                self._debug_log('Skipping empty merged page %s', global_index + 1)
                continue
            documents.append(document)

        if not documents:
            raise MistralOCRBatchError(
                f'Mistral OCR processed {total_pages} pages of {self.file_name} but none contained usable content; '
                'refusing to publish an empty knowledge base.'
            )

        log.info(
            'Batched Mistral OCR merged %s/%s pages from %s batches into %s documents (skipped %s empty pages)',
            len(merged_pages),
            total_pages,
            completed_batches,
            len(documents),
            skipped_empty,
        )
        return documents

    def _process_results(self, ocr_response: Dict[str, Any]) -> List[Document]:
        """Process OCR results into Document objects with enhanced metadata and memory efficiency."""
        pages_data = ocr_response.get('pages')
        if not pages_data:
            log.warning('No pages found in OCR response.')
            return [
                Document(
                    page_content='No text content found',
                    metadata={'error': 'no_pages', 'file_name': self.file_name},
                )
            ]

        documents = []
        total_pages = len(pages_data)
        skipped_pages = 0

        # Process pages in a memory-efficient way
        for page_data in pages_data:
            page_content = page_data.get('markdown')
            page_index = page_data.get('index')  # API uses 0-based index

            if page_content is None or page_index is None:
                skipped_pages += 1
                self._debug_log(
                    "Skipping page due to missing 'markdown' or 'index'. Data keys: %s", list(page_data.keys())
                )
                continue

            # Clean up content efficiently with early exit for empty content
            if isinstance(page_content, str):
                cleaned_content = page_content.strip()
            else:
                cleaned_content = str(page_content).strip()

            if not cleaned_content:
                skipped_pages += 1
                self._debug_log('Skipping empty page %s', page_index)
                continue

            # Create document with optimized metadata
            documents.append(
                Document(
                    page_content=cleaned_content,
                    metadata={
                        'page': page_index,  # 0-based index from API
                        'page_label': page_index + 1,  # 1-based label for convenience
                        'total_pages': total_pages,
                        'file_name': self.file_name,
                        'file_size': self.file_size,
                        'processing_engine': 'mistral-ocr',
                        'content_length': len(cleaned_content),
                    },
                )
            )

        if skipped_pages > 0:
            log.info('Processed %s pages, skipped %s empty/invalid pages', len(documents), skipped_pages)

        if not documents:
            # Case where pages existed but none had valid markdown/index
            log.warning('OCR response contained pages, but none had valid content/index.')
            return [
                Document(
                    page_content='No valid text content found in document',
                    metadata={
                        'error': 'no_valid_pages',
                        'total_pages': total_pages,
                        'file_name': self.file_name,
                    },
                )
            ]

        return documents

    def load(self) -> List[Document]:
        """
        Executes the full OCR workflow and returns one Document per original page.

        Routing:
        - PDFs at or below ``max_pages_per_batch`` keep the original single
          request path: ``use_base64`` sends the whole document as a data URL,
          otherwise the file is uploaded and referenced by a signed URL.
        - Larger PDFs are split into disjoint page-range batches (the hosted/Azure
          limit is 30 pages per request), OCR'd batch by batch using the same
          transport mode, and merged by original page number with stable
          image-reference qualification.

        Failures are logged and re-raised (instead of returning an error
        Document). The ingestion router marks the file ``failed`` and persists
        neither extracted content nor vector chunks, so a failed batch can never
        publish a seemingly complete half-knowledge base. Per-request retries
        and keyed page merging guarantee retries never duplicate pages.

        Returns:
            A list of Document objects ordered by original page number.
        """
        start_time = time.time()

        try:
            total_pages = self._get_pdf_page_count()

            if total_pages > self.max_pages_per_batch:
                # Oversized PDF (e.g. 31/61/128 pages against the 30-page cap):
                # submit disjoint page-range batches and merge by original page.
                # The batch transport follows use_base64 (data URL vs upload+URL).
                documents = self._load_batched(total_pages)
            elif self.use_base64:
                # Small enough for one request: original data-URL behavior.
                documents = self._process_results(self._process_ocr(self._get_file_data_url()))
            else:
                # Small enough for one request: keep the original upload flow;
                # _run_ocr_on_pdf deletes the remote copy in a finally block.
                ocr_response = self._run_ocr_on_pdf(self.file_path, self.file_name)
                documents = self._process_results(ocr_response)

            total_time = time.time() - start_time
            log.info('Sync OCR workflow completed in %.2fs, produced %s documents', total_time, len(documents))

            return documents

        except Exception as e:
            total_time = time.time() - start_time
            log.error(f'An error occurred during the loading process after {total_time:.2f}s: {e}')
            # Re-raise so the caller marks the file failed and rolls back
            # publication. Returning an error Document here would index the error
            # text as if it were extracted knowledge (and, for batched runs,
            # could mask missing pages as a completed document).
            raise
