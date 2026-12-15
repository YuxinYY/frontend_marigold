<script lang="ts">
	import { onMount, tick, onDestroy } from 'svelte';
	import { get } from 'svelte/store';
	import { user } from '$lib/stores';
	import ExperimentParameters from '$lib/components/cloudmr/ExperimentParameters.svelte';
	import CloudMRPage from '$lib/components/cloudmr/CloudMRPage.svelte';
	import {
		getBrainConnection,
		getBrainJob,
		linkBrainAccount,
		unlinkBrainAccount,
		chatWithBrain,
		getBrainFiles,
		uploadBrainFile,
		getBrainComputingUnits,
		approveBrainAction,
		type BrainPageContext,
		type BrainResponse,
		type ApprovalAction,
		type CloudMRApp
	} from '$lib/apis/cloudmr';

	let monitor: ReturnType<typeof setTimeout>;
	let watchJob = '',
		jobState = '';
	onDestroy(() => clearTimeout(monitor));
	let chainEnabled = false,
		chainSource = '';
	let noiseSource = 'synthetic',
		relativeStd = 0.01,
		seed = 42,
		noiseId = '';
	type Review = {
		action: ApprovalAction;
		context: BrainPageContext;
		setup: BrainPageContext['setup'];
	};
	let linked = false,
		configured = false,
		busy = false,
		error = '',
		email = '',
		password = '',
		sessionId = '',
		message = '';
	let history: { question: string; reply: BrainResponse }[] = [];
	let transcript: HTMLDivElement;
	let files: Awaited<ReturnType<typeof getBrainFiles>>['files'] = [];
	let units: Awaited<ReturnType<typeof getBrainComputingUnits>>['computingUnits'] = [];
	let context: BrainPageContext = { appId: 'central', page: 'jobs', setup: {} };
	let draft = '{}',
		review: Review | null = null,
		validationId = '',
		jobId = '';
	const pretty = (value: unknown) => JSON.stringify(value, null, 2);
	const token = () => localStorage.token;

	let uploadStatus = '';
	const roles = {
		signal_file_id: { label: 'Signal', accept: '.dat' },
		noise_file_id: { label: 'Noise', accept: '.dat' },
		sequence_id: { label: 'Sequence', accept: '.seq,.mtrk' },
		field_id: { label: 'Body model', accept: '.zip' }
	};
	type Role = keyof typeof roles;
	const mroRoles: Role[] = ['signal_file_id', 'noise_file_id'];
	const camrieRoles: Role[] = ['sequence_id', 'field_id'];
	let pages: Partial<Record<BrainPageContext['appId'], BrainPageContext>> = {};
	const storageKey = () => 'cloudmr-brain-workspace:' + get(user)?.id;
	function remember() {
		if (!sessionId || !get(user)?.id) return;
		pages[context.appId] = structuredClone({ ...context, jobId: jobId || null });
		try {
			const encoded = JSON.stringify({ sessionId, active: context.appId, pages });
			// Page snapshots contain IDs and settings. Keep credentials, signed URLs and
			// approval proofs out of browser persistence, including advanced JSON input.
			if (
				encoded.length < 128 * 1024 &&
				!/https?:\/\/|"(?:password|token|secret|signature|submissionApproval|correctionApproval|resubmissionApproval)"\s*:/i.test(
					encoded
				)
			)
				sessionStorage.setItem(storageKey(), encoded);
			else sessionStorage.removeItem(storageKey());
		} catch {
			/* A disabled/full session store must not prevent a tool request. */
		}
	}
	function restore(saved: string | null) {
		if (!saved) return;
		try {
			const state = JSON.parse(saved);
			if (
				typeof state.sessionId !== 'string' ||
				!state.pages ||
				!['central', 'camrie', 'mroptimum'].includes(state.active)
			)
				return;
			const restored: typeof pages = {};
			for (const appId of ['central', 'camrie', 'mroptimum'] as const) {
				const page = state.pages[appId];
				if (
					page?.appId === appId &&
					page.setup &&
					typeof page.setup === 'object' &&
					!Array.isArray(page.setup)
				)
					restored[appId] = page;
			}
			if (!restored[state.active as BrainPageContext['appId']]) return;
			pages = restored;
			sessionId = state.sessionId;
			setPage(structuredClone(pages[state.active as BrainPageContext['appId']]!));
		} catch {
			/* Ignore an invalid saved page. */
		}
	}
	function setPage(next: BrainPageContext) {
		uploadStatus = '';
		context = next;
		jobId = next.jobId ?? '';
		draft = pretty(next.setup);
		review = null;
		validationId = '';
	}
	function reset() {
		pages = {};
		try {
			sessionStorage.removeItem(storageKey());
		} catch {}
		chainSource = '';
		chainEnabled = false;
		clearTimeout(monitor);
		watchJob = '';
		jobState = '';
		sessionId = crypto.randomUUID();
		history = [];
		message = jobId = error = '';
		files = [];
		units = [];
		setPage({ appId: 'central', page: 'jobs', setup: {} });
	}
	async function run(work: () => Promise<void>) {
		if (busy) return;
		busy = true;
		error = '';
		try {
			await work();
		} catch (e) {
			const code = e instanceof Error ? e.message : 'Request failed';
			if (['brain_account_not_linked_or_expired', 'brain_authentication_failed'].includes(code)) {
				linked = false;
				reset();
			}
			error = code;
		} finally {
			remember();
			busy = false;
		}
	}
	onMount(() => {
		let saved: string | null = null;
		try {
			if (get(user)?.id) saved = sessionStorage.getItem(storageKey());
		} catch {}
		reset();
		restore(saved);
		void run(async () => {
			const status = await getBrainConnection(token());
			configured = status.configured;
			linked = status.linked;
			if (linked && context.appId !== 'central') await catalogue(context.appId);
		});
	});
	function connect() {
		const secret = password;
		password = '';
		return run(async () => {
			const result = await linkBrainAccount(token(), email.trim(), secret);
			linked = result.linked;
			email = '';
			reset();
		});
	}
	async function catalogue(app: CloudMRApp) {
		files = [];
		units = [];
		const result = await Promise.allSettled([
			getBrainFiles(token(), app),
			getBrainComputingUnits(token(), app)
		]);
		if (result[0].status === 'fulfilled') files = result[0].value.files;
		if (result[1].status === 'fulfilled') units = result[1].value.computingUnits;
		for (const item of result) if (item.status === 'rejected') throw item.reason;
	}
	function choose(app: BrainPageContext['appId']) {
		return run(async () => {
			pages[context.appId] = structuredClone(snapshot());
			jobId = '';
			files = [];
			units = [];
			if (app === 'central') {
				setPage({ appId: app, page: 'jobs', setup: {} });
				return;
			}
			if (pages[app]) {
				setPage(structuredClone(pages[app]!));
				await catalogue(app);
				return;
			}
			setPage({
				appId: app,
				page: 'setup',
				setupRevision: 1,
				selectedFileIds: [],
				setup:
					app === 'camrie'
						? {
								b0: 3,
								fov_mm: [300, 300],
								matrix: [64, 64],
								num_slices: 1,
								image_plane: { slice_thickness: 2, pixel_spacing: [4.6875, 4.6875] },
								reconstructor: { task: {} }
							}
						: {
								analysis_method: 'AM',
								reconstruction: 'RSS',
								sampling: 'full',
								requested_output: 'snr_map',
								no_flip_angle_correction: true
							}
			});
			await catalogue(app);
		});
	}
	function edit() {
		review = null;
		validationId = '';
		context = {
			...context,
			setupRevision: (context.setupRevision ?? 0) + 1,
			correctionProposalId: null
		};
	}
	function snapshot(): BrainPageContext {
		let setup;
		try {
			setup = JSON.parse(draft);
		} catch {
			throw new Error('Check the JSON in Experiment settings.');
		}
		if (!setup || Array.isArray(setup) || typeof setup !== 'object')
			throw new Error('Settings must be a JSON object.');
		return { ...context, setup, jobId: jobId || null };
	}
	function selected(page: BrainPageContext, role: Role) {
		const value = page.setup[role];
		if (page.appId === 'mroptimum') return String(value ?? '');
		return files.find((file) => file.filename === value)?.id ?? '';
	}
	function selectedIds(page: BrainPageContext) {
		return (page.appId === 'camrie' ? camrieRoles : mroRoles)
			.map((role) => selected(page, role))
			.filter(Boolean);
	}
	function selectFile(role: Role, id: string) {
		const page = snapshot();
		const file = files.find((item) => item.id === id);
		if (file) page.setup[role] = page.appId === 'camrie' ? file.filename : file.id;
		else delete page.setup[role];
		delete page.setup.validationId;
		delete page.setup.validationProfile;
		page.selectedFileIds = selectedIds(page);
		setPage(page);
		edit();
	}
	function upload(role: Role, input: HTMLInputElement) {
		const file = input.files?.[0];
		input.value = '';
		const app = context.appId;
		if (!file || app === 'central') return;
		return run(async () => {
			uploadStatus = '';
			snapshot();
			if (!file.size) throw new Error('This file is empty. Choose another file.');
			if (!roles[role].accept.split(',').some((ext) => file.name.toLowerCase().endsWith(ext)))
				throw new Error('Choose a ' + roles[role].accept + ' file.');
			if (app === 'mroptimum' && file.size > 256 * 1024 * 1024)
				throw new Error('MR Optimum validation supports up to 256 MiB per file.');
			uploadStatus = 'Uploading ' + file.name + '…';
			try {
				const saved = await uploadBrainFile(token(), app, file);
				files = [saved, ...files.filter((item) => item.id !== saved.id)];
				selectFile(role, saved.id);
				uploadStatus = saved.filename + ' selected. Validate the updated setup.';
			} catch (e) {
				uploadStatus = '';
				throw e;
			}
		});
	}
	function reviewMessage() {
		const page = context;
		const names: Record<string, string> = {};
		if (!page.setup.task)
			for (const role of page.appId === 'camrie' ? camrieRoles : mroRoles) {
				const file = files.find((f) => f.id === selected(page, role));
				if (file) names[roles[role].label] = file.filename;
			}
		return (
			'Prepare this experiment for submission and show the approval request. Do not submit yet. Use these settings exactly: ' +
			JSON.stringify(snapshot().setup) +
			'. ' +
			(Object.keys(names).length ? ' Selected files: ' + JSON.stringify(names) : '')
		);
	}
	function updateParameters(setup: BrainPageContext['setup']) {
		if (context.appId === 'camrie') {
			const fov = setup.fov_mm as number[];
			const matrix = setup.matrix as number[];
			setup.image_plane = {
				...(setup.image_plane as object),
				pixel_spacing: fov.map((n, i) => n / matrix[i])
			};
		}
		delete setup.validationId;
		delete setup.validationProfile;
		context = { ...context, setup };
		draft = pretty(setup);
		edit();
	}
	function validateCurrentSetup() {
		try {
			const page = snapshot();
			if (
				page.appId === 'mroptimum' &&
				!page.setup.task &&
				!page.setup.validationProfile &&
				!(page.setup.signal_file_id && page.setup.noise_file_id)
			) {
				error =
					'No MRO input files are selected. Prepare inputs from your completed CAMRIE job, or select signal and noise files.';
				return;
			}
			void send('Validate this setup and its inputs. Explain any issues. Do not submit.');
		} catch (e) {
			error = e instanceof Error ? e.message : 'Check experiment settings.';
		}
	}
	function hasRows(value: unknown) {
		return Array.isArray(value) && value.length > 0;
	}
	async function receive(reply: BrainResponse) {
		const data = reply.data ?? {};
		if (reply.toolCalls?.some((call) => call.error === 'approval_payload_mismatch')) {
			error =
				'Approval did not match the requested setup. No job was submitted. Click Review submission again to request a fresh approval.';
		}
		const repairs = Array.isArray(data.repairWorkflows) ? data.repairWorkflows : [];
		for (const r of repairs)
			if (r.workflow?.workflowId) context = { ...context, workflowId: r.workflow.workflowId };
		const checks =
			context.appId === 'camrie' ? data.camrieSetupValidations : data.mroSetupValidations;
		if (Array.isArray(checks) && checks.length) {
			const last = checks.at(-1);
			validationId = ['completed', 'failed'].includes(last.state) ? '' : last.validationId;
		}
		for (const key of ['camrieSubmissions', 'mroptimumSubmissions', 'jobRecoveries']) {
			const rows = data[key];
			if (Array.isArray(rows) && rows.at(-1)?.jobId) {
				jobId = rows.at(-1).jobId;
				context = { ...context, jobId };
				if (key === 'camrieSubmissions' && chainEnabled) chainSource = jobId;
				watchJob = jobId;
				clearTimeout(monitor);
				monitor = setTimeout(() => watch(), 5000);
			}
		}
		if (reply.status === 'failed') return;
		const applied = reply.actions?.find((a) => a.type === 'apply_setup')?.payload;
		if (applied?.setup && typeof applied.setup === 'object' && !Array.isArray(applied.setup)) {
			const handoff = applied.appId === 'mroptimum';
			const base: BrainPageContext = handoff
				? {
						appId: 'mroptimum',
						page: 'setup',
						setup: {},
						selectedFileIds: Array.isArray(applied.selectedFileIds) ? applied.selectedFileIds : []
					}
				: context;
			setPage({
				...base,
				setup: applied.setup as BrainPageContext['setup'],
				setupRevision: Number(applied.setupRevision ?? (base.setupRevision ?? 0) + 1),
				correctionProposalId: null
			});
			if (handoff) {
				jobId = '';
				await catalogue('mroptimum');
			}
			return;
		}
		const correction = repairs.find(
			(r) => r.status === 'awaiting_user_approval' && r.proposalId && r.correctedSetup
		);
		if (correction) {
			review = {
				action: 'apply_setup_correction',
				context: { ...context, correctionProposalId: correction.proposalId },
				setup: correction.correctedSetup
			};
			return;
		}
		const plan = Array.isArray(data.jobRecoveries)
			? data.jobRecoveries.find(
					(r) =>
						r.status === 'awaiting_user_approval' && r.planId && r.sourceJobId && r.approvalSetup
				)
			: null;
		if (plan && context.page === 'setup') {
			review = {
				action: 'resubmit_job',
				context: {
					...context,
					resubmissionPlanId: plan.planId,
					resubmissionSourceJobId: plan.sourceJobId
				},
				setup: plan.approvalSetup
			};
			return;
		}
		const card = reply.actions?.find((a) => a.type === 'approve_submission')?.payload;
		if (!card?.setup || typeof card.setup !== 'object' || Array.isArray(card.setup)) return;
		const action = card.action;
		if (action !== 'submit_camrie_simulation' && action !== 'submit_mroptimum_job') return;
		const appId = action === 'submit_camrie_simulation' ? 'camrie' : 'mroptimum';
		const setup = card.setup as BrainPageContext['setup'];
		if (
			appId === 'mroptimum' &&
			context.appId === appId &&
			context.selectedFileIds?.length &&
			Array.isArray(card.fileIds)
		) {
			const ids = card.fileIds;
			if (context.selectedFileIds.some((id) => !ids.includes(id))) {
				throw new Error(
					'Brain resolved different files. Check the file selection and use unique filenames before approval.'
				);
			}
		}
		review = {
			action,
			setup,
			context: {
				...(context.appId === appId ? context : {}),
				appId,
				page: 'setup',
				setup,
				selectedFileIds: Array.isArray(card.fileIds) ? card.fileIds : [],
				computingUnitId: typeof card.computingUnitId === 'string' ? card.computingUnitId : null,
				setupRevision: typeof card.setupRevision === 'number' ? card.setupRevision : null
			}
		};
	}

	async function watch() {
		if (!watchJob || !linked) return;
		if (busy) {
			monitor = setTimeout(() => watch(), 5000);
			return;
		}
		const id = watchJob;
		try {
			const response = await getBrainJob(token(), id);
			if (id !== watchJob) return;
			const job = (response.job ?? response) as Record<string, unknown>;
			jobState = String(job.status ?? 'unknown');
			if (['completed', 'failed', 'cancelled'].includes(jobState)) {
				watchJob = '';
				if (jobState === 'completed' && chainSource === id && chainEnabled) {
					chainSource = '';
					await send(handoffMessage(id), 'handoff');
					return;
				}
				await send(
					'Job ' +
						id +
						' is ' +
						jobState +
						'. Inspect its results and explain the next step. Do not submit or retry.',
					'job'
				);
				return;
			}
			monitor = setTimeout(() => watch(), 5000);
		} catch (e) {
			watchJob = '';
			error = e instanceof Error ? e.message : 'Job monitoring failed.';
		}
	}
	function handoffMessage(id: string) {
		if (noiseSource === 'file' && !noiseId.trim())
			throw new Error('Select a compatible noise file first.');
		if (
			noiseSource === 'synthetic' &&
			(!(relativeStd > 0 && relativeStd <= 1) ||
				!Number.isInteger(seed) ||
				seed < 0 ||
				seed >= 2 ** 32)
		)
			throw new Error('Check the synthetic noise settings.');
		return (
			'Prepare MR Optimum Analytical/RSS inputs from completed CAMRIE job ' +
			id +
			'. ' +
			(noiseSource === 'synthetic'
				? 'I explicitly choose synthetic complex Gaussian noise, relativeStd ' +
					relativeStd +
					' and seed ' +
					seed +
					'.'
				: 'Use my noise file ID ' + noiseId + '.') +
			' Do not submit.'
		);
	}
	function send(question: string, mode: 'chat' | 'poll' | 'job' | 'approve' | 'handoff' = 'chat') {
		if (!question.trim() || busy) return;
		return run(async () => {
			const pending = review;
			review = null;
			let page = mode === 'job' || mode === 'handoff' ? context : snapshot();
			let approvalRef: string | undefined;
			if (mode === 'approve') {
				if (!pending) throw new Error('Request a fresh review.');
				page = pending.context;
				approvalRef = (await approveBrainAction(token(), { ...pending, sessionId })).approvalRef;
			} else if (mode === 'poll') page = { ...page, setup: { ...page.setup, validationId } };
			else if (mode === 'job' || mode === 'handoff')
				page = {
					appId: 'central',
					page: 'jobs',
					setup: {},
					jobId: mode === 'job' && question.startsWith('List') ? null : jobId || null
				};
			try {
				const reply = await chatWithBrain(token(), {
					message: question,
					sessionId,
					context: page,
					approvalRef
				});
				if (question === message) message = '';
				history = [...history, { question, reply }];
				if (mode === 'chat' || (mode === 'approve' && pending?.action.startsWith('submit_')))
					context = page;
				await tick();
				transcript.scrollTop = transcript.scrollHeight;
				await receive(reply);
			} catch (e) {
				if (approvalRef)
					throw new Error('Approval sent. Check your jobs and setup before trying again.');
				throw e;
			}
		});
	}
</script>

<CloudMRPage title="Brain chat">
	<fieldset disabled={busy} class="min-w-0 space-y-4 text-sm">
		{#if linked}
			<div class="flex flex-wrap items-center gap-2">
				<strong class="mr-auto">CloudMR Brain</strong>
				<button on:click={reset}>New conversation</button>
				<button
					on:click={() =>
						run(async () => {
							await unlinkBrainAccount(token());
							linked = false;
							reset();
						})}>Unlink account</button
				>
			</div>
			<div class="flex flex-wrap gap-2">
				{#each ['central', 'camrie', 'mroptimum'] as app}
					<button
						aria-pressed={app === context.appId}
						disabled={app === context.appId}
						on:click={() => choose(app as BrainPageContext['appId'])}
						>{app === 'central' ? 'General' : app === 'camrie' ? 'CAMRIE' : 'MR Optimum'}</button
					>
				{/each}
				<button
					on:click={() =>
						send('List my recent jobs and their status. Do not submit anything.', 'job')}
					>List my jobs</button
				>
			</div>
			{#if context.page === 'setup'}
				<details class="rounded-xl border border-base-200 p-3 dark:border-base-800" open>
					<summary class="cursor-pointer font-medium"
						>Experiment settings · revision {context.setupRevision}</summary
					>
					<div class="mt-3 grid gap-3">
						<label
							>Computing unit
							<select
								value={context.computingUnitId ?? ''}
								on:change={(e) => {
									context = { ...context, computingUnitId: e.currentTarget.value || null };
									edit();
								}}
							>
								<option value="">No selection</option>
								{#each units as unit}<option value={unit.computingUnitId}
										>{unit.alias} · {unit.mode} · {unit.status}</option
									>{/each}
							</select></label
						>
						{#if !context.setup.task}
							<div class="grid gap-3 sm:grid-cols-2">
								{#each context.appId === 'camrie' ? camrieRoles : mroRoles as role (role)}
									{@const field = roles[role]}
									{@const current = selected(context, role)}
									<div class="min-w-0 space-y-2">
										<label
											>{field.label} file
											<select
												value={current}
												on:change={(e) => {
													const id = e.currentTarget.value;
													run(async () => selectFile(role, id));
												}}
											>
												<option value="">Choose a Brain file</option>
												{#each files.filter((item, index) => (context.appId !== 'camrie' || files.findIndex((f) => f.filename === item.filename) === index) && field.accept
															.split(',')
															.some((ext) => item.filename?.toLowerCase().endsWith(ext))) as file}
													<option value={file.id}
														>{file.filename}{files.some(
															(f) => f.filename === file.filename && f.id !== file.id
														)
															? context.appId === 'camrie'
																? ' · newest upload'
																: ' · ' + String(file.id).slice(0, 8)
															: ''}</option
													>
												{/each}
											</select>
										</label>
										<label
											class="block cursor-pointer rounded-lg border border-dashed border-base-300 px-3 py-2 text-center text-sm focus-within:ring-2"
										>
											{current ? 'Upload replacement' : 'Upload ' + field.label.toLowerCase()} ({field.accept})
											<input
												class="sr-only"
												type="file"
												accept={field.accept}
												on:change={(e) => upload(role, e.currentTarget)}
											/>
										</label>
									</div>
								{/each}
							</div>
							{#if uploadStatus}<p role="status">{uploadStatus}</p>{/if}
						{/if}
						{#if context.appId === 'camrie'}
							<p class="text-xs">
								Validation checks your setup. The Birdcage sample uses separate test files.
							</p>
							<button
								on:click={() => {
									setPage({
										...context,
										setup: { validationProfile: 'birdcage_se2d' },
										selectedFileIds: []
									});
									edit();
								}}>Load Birdcage SE2D validation sample</button
							>
						{/if}
						<ExperimentParameters
							app={context.appId}
							setup={context.setup}
							on:change={(e) => updateParameters(e.detail)}
						/>
						<details>
							<summary>Advanced setup JSON</summary>
							<label
								>Setup JSON<textarea
									class="font-mono text-xs"
									rows="5"
									bind:value={draft}
									on:input={edit}
									on:change={() =>
										run(async () => {
											const next = snapshot();
											if (!next.setup.task) next.selectedFileIds = selectedIds(next);
											context = next;
										})}
								></textarea></label
							>
						</details>
						<div class="flex gap-2">
							<button on:click={validateCurrentSetup}>Validate setup</button>
							{#if validationId}<button
									on:click={() =>
										send(
											'Check the pending validation and report the findings. Do not start a new validation.',
											'poll'
										)}>Check validation</button
								>{/if}
							<button on:click={() => send(reviewMessage())}>Review submission</button>
						</div>
					</div>
				</details>
			{/if}
			{#if jobState}<p role="status">Job {jobId} · {jobState}</p>{/if}
			{#if watchJob}<button
					on:click={() => {
						clearTimeout(monitor);
						watchJob = '';
						chainSource = '';
					}}>Stop monitoring</button
				>{/if}
			<div class="flex flex-wrap gap-2">
				<input
					class="min-w-0 flex-1"
					aria-label="Job ID"
					placeholder="Job ID"
					bind:value={jobId}
					on:input={() => (review = null)}
				/>
				<button
					disabled={!jobId}
					on:click={() =>
						send(
							'Check job ' +
								jobId +
								' and explain its status and any available results. Do not retry.',
							'job'
						)}>Check job</button
				>
				{#if context.appId !== 'mroptimum'}
					<label
						><input type="checkbox" bind:checked={chainEnabled} />Prepare MRO inputs automatically
						when my CAMRIE job completes</label
					>
					<select aria-label="Handoff noise source" bind:value={noiseSource}
						><option value="synthetic">Synthetic demo noise</option><option value="file"
							>My compatible noise file</option
						></select
					>
					{#if noiseSource === 'synthetic'}<label
							>Relative noise standard deviation<input
								type="number"
								min="0.000001"
								step="any"
								bind:value={relativeStd}
							/></label
						><label>Noise seed<input type="number" min="0" step="1" bind:value={seed} /></label
						>{:else}<input aria-label="Noise file ID" bind:value={noiseId} />{/if}
					<button disabled={!jobId} on:click={() => send(handoffMessage(jobId), 'handoff')}
						>Prepare MRO inputs</button
					>
				{/if}
			</div>
			<div
				bind:this={transcript}
				role="log"
				class="max-h-[45vh] space-y-4 overflow-y-auto break-words"
			>
				{#each history as turn}
					<div
						class="ml-auto w-fit max-w-[90%] whitespace-pre-wrap rounded-2xl bg-base-100 px-4 py-2 dark:bg-base-850"
					>
						{turn.question}
					</div>
					<p class="whitespace-pre-wrap leading-relaxed">{turn.reply.message}</p>
					{#each turn.reply.citations ?? [] as citation}<p class="text-xs text-base-500">
							{citation.source} · {citation.locator}
						</p>{/each}
					<details>
						<summary>Tool calls ({turn.reply.toolCalls?.length ?? 0}) · {turn.reply.status}</summary
						>
						{#each turn.reply.toolCalls ?? [] as call}<p>
								{call.name} · {call.status}
								{call.error ?? ''}
							</p>{/each}
						{#each ['mroSetupValidations', 'camrieSetupValidations', 'camrieSubmissions', 'mroptimumSubmissions'] as name}
							{#if hasRows(turn.reply.data?.[name])}<pre>{pretty(turn.reply.data[name])}</pre>{/if}
						{/each}
						<small>Trace {turn.reply.traceId}</small>
					</details>
				{/each}
			</div>
			{#if review}
				<section class="space-y-2 rounded-xl border border-amber-500 p-3">
					<strong
						>{review.action === 'apply_setup_correction'
							? 'Review setup correction'
							: 'Review one real computation'}</strong
					>
					<pre>{pretty(review)}</pre>
					<button
						class="primary"
						on:click={() =>
							send(
								review?.action === 'apply_setup_correction'
									? 'Apply only this signed correction. Do not submit.'
									: review?.action === 'resubmit_job'
										? 'Use resubmit_approved_job once with this signed plan. Do not retry.'
										: 'Submit this signed setup once. Do not retry.',
								'approve'
							)}
						>{review.action === 'apply_setup_correction'
							? 'Approve correction'
							: 'Approve and submit one job'}</button
					>
					<button on:click={() => (review = null)}>Dismiss</button>
				</section>
			{/if}
			<form class="flex items-end gap-2" on:submit|preventDefault={() => send(message)}>
				<textarea
					aria-label="Message Brain"
					rows="2"
					placeholder="Ask about an experiment or a job…"
					maxlength="8000"
					bind:value={message}
					on:keydown={(e) => {
						if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
							e.preventDefault();
							send(message);
						}
					}}
				></textarea>
				<button class="primary" disabled={!message.trim()}>Send</button>
			</form>
		{:else if configured}
			<form class="mx-auto grid max-w-sm gap-4 py-10" on:submit|preventDefault={connect}>
				<h2 class="text-xl font-medium">Link your Brain account</h2>
				<label
					>Brain email<input
						type="email"
						autocomplete="username"
						bind:value={email}
						required
					/></label
				>
				<label
					>Password<input
						type="password"
						autocomplete="current-password"
						bind:value={password}
						required
					/></label
				>
				<button class="primary">Link account</button>
			</form>
		{:else if !busy && !error}
			<p>Set CLOUDMR_BRAIN_API_URL on the Open WebUI server and restart it to enable Brain chat.</p>
		{/if}
		{#if busy}<p role="status">Waiting for Brain…</p>{/if}
		{#if error}<p role="alert" class="text-red-600 dark:text-red-400">{error}</p>{/if}
	</fieldset>
</CloudMRPage>

<style>
	button,
	input,
	textarea,
	select {
		border: 1px solid #8885;
		border-radius: 0.75rem;
		padding: 0.55rem 0.8rem;
		background: transparent;
	}
	label input,
	textarea,
	select {
		display: block;
		width: 100%;
		margin-top: 0.25rem;
	}
	button:hover,
	button[aria-pressed='true'] {
		background: #8882;
	}
	button.primary {
		background: #155b96;
		color: white;
	}
	button:disabled:not([aria-pressed='true']) {
		opacity: 0.55;
	}
	pre {
		font-size: 0.75rem;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		max-height: 16rem;
		overflow: auto;
		padding: 0.75rem;
		background: #8881;
	}
	summary {
		cursor: pointer;
	}
</style>
