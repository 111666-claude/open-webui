<script lang="ts">
	import { getContext, onDestroy } from 'svelte';
	import { toast } from 'svelte-sonner';

	const i18n: any = getContext('i18n');

	import Modal from '$lib/components/common/Modal.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';
	import CheckCircle from '$lib/components/icons/CheckCircle.svelte';
	import Minus from '$lib/components/icons/Minus.svelte';
	import ExclamationCircle from '$lib/components/icons/ExclamationCircle.svelte';
	import { applyDefaultPinnedModels, type PinnedModelsApplyEvent } from '$lib/apis/users';

	export let show = false;
	export let includeAdmins = true;
	// Fired after a successful run so the admin's own sidebar can refresh if needed
	export let onApplied: (() => void) | null = null;

	type Row = {
		user_id: string;
		status: 'updated' | 'skipped' | 'failed';
		error?: string;
		attempts?: number;
	};

	let running = false;
	let processed = 0;
	let total = 0;
	let rows: Row[] = [];
	let summary: PinnedModelsApplyEvent | null = null;
	let abortController: AbortController | null = null;

	$: progress = total > 0 ? Math.round((processed / total) * 100) : 0;

	const reset = () => {
		processed = 0;
		total = 0;
		rows = [];
		summary = null;
	};

	const run = async () => {
		if (running) return;
		reset();
		running = true;
		abortController = new AbortController();

		try {
			const response = await applyDefaultPinnedModels(localStorage.token, {
				includeAdmins,
				signal: abortController.signal
			});

			const reader = response.body!.getReader();
			const decoder = new TextDecoder();
			let buffer = '';

			while (true) {
				const { value, done } = await reader.read();
				if (done) break;
				buffer += decoder.decode(value, { stream: true });

				const chunks = buffer.split('\n\n');
				buffer = chunks.pop() ?? '';
				for (const chunk of chunks) {
					const line = chunk.split('\n').find((entry) => entry.startsWith('data:'));
					if (!line) continue;

					const event: PinnedModelsApplyEvent = JSON.parse(line.slice(5).trim());
					if (event.type === 'error') {
						throw new Error(event.error ?? 'Unexpected stream error');
					}
					if (event.type === 'done') {
						summary = event;
						processed = event.total ?? processed;
						continue;
					}
					if (typeof event.index === 'number' && event.user_id && event.status) {
						total = event.total ?? total;
						processed = event.index;
						rows = [
							...rows,
							{
								user_id: event.user_id,
								status: event.status,
								error: event.error,
								attempts: event.attempts
							}
						];
					}
				}
			}

			if (summary && (summary.failed ?? 0) === 0) {
				toast.success(
					$i18n.t('Applied default pinned models to {{count}} account(s)', {
						count: summary.total
					})
				);
				onApplied?.();
			} else if (summary) {
				toast.error(
					$i18n.t('{{failed}} of {{total}} account(s) failed; retry to try again', {
						failed: summary.failed,
						total: summary.total
					})
				);
			}
		} catch (error: any) {
			if (error?.name === 'AbortError') {
				toast.warning($i18n.t('Applying default pinned models was cancelled'));
			} else {
				toast.error(error?.message ?? `${error}`);
			}
		} finally {
			running = false;
			abortController = null;
		}
	};

	const cancel = () => {
		abortController?.abort();
	};

	const close = () => {
		if (running) return;
		show = false;
	};

	// Re-arm the confirmation step whenever the modal reopens.
	let lastShow = false;
	$: if (show && !lastShow) {
		reset();
	}
	lastShow = show;

	onDestroy(() => abortController?.abort());
</script>

<Modal
	bind:show
	size="sm"
	onRequestClose={close}
	ariaLabel={$i18n.t('Apply Default Pinned Models')}
>
	<div class="flex flex-col gap-3 p-4">
		<div class="flex items-start justify-between gap-2">
			<div>
				<h3 class="text-sm font-medium text-base-900 dark:text-base-0">
					{$i18n.t('Apply Default Pinned Models')}
				</h3>
				<p class="mt-0.5 text-xs text-base-500 dark:text-base-400">
					{$i18n.t(
						'Overwrites each account sidebar with the current admin default, minus models that account cannot see. Users can still reorder afterwards.'
					)}
				</p>
			</div>
			<button
				type="button"
				class="rounded-lg p-1 text-base-400 transition hover:bg-base-1000/5 disabled:opacity-40 dark:hover:bg-base-0/5"
				aria-label={$i18n.t('Close')}
				disabled={running}
				on:click={close}
			>
				<XMark className="size-4" />
			</button>
		</div>

		{#if !summary && !running && rows.length === 0}
			<div
				class="rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400"
			>
				{$i18n.t(
					'This replaces every account custom pinned list. It does not run on login, so personal changes made afterwards are kept until you apply again.'
				)}
			</div>
		{/if}

		{#if total > 0}
			<div>
				<div
					class="mb-1 flex items-center justify-between text-xs text-base-500 dark:text-base-400"
				>
					<span>
						{$i18n.t('{{processed}} / {{total}} accounts', { processed, total })}
					</span>
					<span>{progress}%</span>
				</div>
				<div
					class="h-1.5 w-full overflow-hidden rounded-full bg-base-100 dark:bg-base-850"
					role="progressbar"
					aria-valuemin="0"
					aria-valuemax="100"
					aria-valuenow={progress}
				>
					<div
						class="h-full rounded-full bg-base-900 transition-all duration-200 dark:bg-base-100"
						style={`width: ${progress}%`}
					></div>
				</div>
			</div>
		{/if}

		{#if rows.length > 0}
			<div
				class="max-h-56 min-h-0 overflow-y-auto rounded-lg border border-base-100 dark:border-base-850"
			>
				{#each rows as row (row.user_id)}
					<div
						class="flex items-center gap-2 border-b border-base-50 px-2.5 py-1.5 text-xs last:border-b-0 dark:border-base-850"
					>
						{#if row.status === 'updated'}
							<CheckCircle className="size-3.5 shrink-0 text-[#4f7a5a] dark:text-[#8db395]" />
						{:else if row.status === 'skipped'}
							<Minus className="size-3.5 shrink-0 text-base-400" />
						{:else}
							<ExclamationCircle className="size-3.5 shrink-0 text-red-500" />
						{/if}
						<span class="min-w-0 flex-1 truncate font-mono text-base-600 dark:text-base-300">
							{row.user_id}
						</span>
						<span class="shrink-0 uppercase text-[0.625rem] text-base-400">
							{$i18n.t(row.status.charAt(0).toUpperCase() + row.status.slice(1))}
							{#if row.attempts && row.attempts > 1}({row.attempts}){/if}
						</span>
					</div>
					{#if row.status === 'failed' && row.error}
						<div class="bg-red-500/5 px-2.5 py-1 text-[0.6875rem] text-red-500 dark:bg-red-500/10">
							{row.error}
						</div>
					{/if}
				{/each}
			</div>
		{/if}

		{#if summary}
			<div class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-base-500 dark:text-base-400">
				<span>{$i18n.t('Updated')}: {summary.updated ?? 0}</span>
				<span>{$i18n.t('Skipped')}: {summary.skipped ?? 0}</span>
				<span class:text-red-500={(summary.failed ?? 0) > 0}>
					{$i18n.t('Failed')}: {summary.failed ?? 0}
				</span>
				<span>{$i18n.t('Elapsed')}: {summary.elapsed_seconds ?? 0}s</span>
			</div>
		{/if}

		<div class="flex justify-end gap-2 pt-1">
			{#if running}
				<button
					type="button"
					class="flex h-8 items-center rounded-lg border border-base-200 px-3 text-xs font-normal text-base-600 transition hover:bg-base-50 dark:border-base-800 dark:text-base-300 dark:hover:bg-base-850"
					on:click={cancel}
				>
					{$i18n.t('Cancel')}
				</button>
			{:else}
				<button
					type="button"
					class="flex h-8 items-center rounded-lg border border-base-200 px-3 text-xs font-normal text-base-600 transition hover:bg-base-50 dark:border-base-800 dark:text-base-300 dark:hover:bg-base-850"
					on:click={close}
				>
					{$i18n.t('Close')}
				</button>
				{#if summary && (summary.failed ?? 0) > 0}
					<button
						type="button"
						class="flex h-8 items-center gap-1.5 rounded-lg bg-base-900 px-3 text-xs font-normal text-base-0 transition hover:bg-base-1000 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
						on:click={run}
					>
						{$i18n.t('Retry')}
					</button>
				{:else if !summary}
					<button
						type="button"
						class="flex h-8 items-center gap-1.5 rounded-lg bg-base-900 px-3 text-xs font-normal text-base-0 transition hover:bg-base-1000 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
						on:click={run}
					>
						{$i18n.t('Apply Default Pinned Models')}
					</button>
				{/if}
			{/if}
		</div>

		{#if running && processed === 0}
			<div class="flex items-center justify-center py-2 text-xs text-base-400">
				<Spinner className="mr-2 size-4" />
				{$i18n.t('Preparing account list...')}
			</div>
		{/if}
	</div>
</Modal>
