<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	export let setup: Record<string, any>;
	export let app: string;
	const dispatch = createEventDispatcher();
	function change(key: string, value: unknown) {
		dispatch('change', { ...setup, [key]: value });
	}
	function plane(key: string, value: unknown) {
		change('image_plane', { ...setup.image_plane, [key]: value });
	}
	$: cross = setup.task?.options?.crossApp;
</script>

<div class="grid gap-3 sm:grid-cols-2">
	{#if app === 'camrie'}
		<label
			>Field strength (T)<input
				type="number"
				min="0.01"
				step="any"
				value={setup.b0 ?? 3}
				on:change={(e) => change('b0', +e.currentTarget.value)}
			/></label
		>
		<label
			>Slices<input
				type="number"
				min="1"
				step="1"
				value={setup.num_slices ?? 1}
				on:change={(e) => change('num_slices', +e.currentTarget.value)}
			/></label
		>
		{#each [0, 1] as axis}
			<label
				>Field of view {axis === 0 ? 'X' : 'Y'} (mm)<input
					type="number"
					min="0.01"
					step="any"
					value={setup.fov_mm?.[axis] ?? 300}
					on:change={(e) => {
						const v = [...(setup.fov_mm ?? [300, 300])];
						v[axis] = +e.currentTarget.value;
						change('fov_mm', v);
					}}
				/></label
			>
			<label
				>Matrix {axis === 0 ? 'X' : 'Y'}<input
					type="number"
					min="1"
					step="1"
					value={setup.matrix?.[axis] ?? 64}
					on:change={(e) => {
						const v = [...(setup.matrix ?? [64, 64])];
						v[axis] = +e.currentTarget.value;
						change('matrix', v);
					}}
				/></label
			>
		{/each}
		<label
			>Slice thickness (mm)<input
				type="number"
				min="0.01"
				step="any"
				value={setup.image_plane?.slice_thickness ?? 2}
				on:change={(e) => plane('slice_thickness', +e.currentTarget.value)}
			/></label
		>
	{:else if cross}
		<p class="sm:col-span-2">Prepared CAMRIE inputs use the supported Analytical / RSS profile.</p>
		{#each ['cartesianSamplingConfirmed', 'fftConventionConfirmed', ...(cross.noiseModel ? [] : ['noiseScaleConfirmed'])] as flag}
			<label
				><input
					type="checkbox"
					checked={cross[flag] === true}
					on:change={(e) =>
						change('task', {
							...setup.task,
							options: {
								...setup.task.options,
								crossApp: { ...cross, [flag]: e.currentTarget.checked }
							}
						})}
				/>I reviewed {flag === 'cartesianSamplingConfirmed'
					? 'Cartesian sampling'
					: flag === 'fftConventionConfirmed'
						? 'the Fourier convention'
						: 'the noise scale'}</label
			>
		{/each}
	{:else}
		<label
			>Analysis<select
				value={setup.analysis_method ?? 'AM'}
				on:change={(e) => change('analysis_method', e.currentTarget.value)}
				><option value="AM">Analytical</option><option value="MREP">Multiple Replica</option><option
					value="PMR">Pseudo Multiple Replica</option
				><option value="GPMR">Generalized Pseudo Replica</option></select
			></label
		>
		<label
			>Reconstruction<select
				value={setup.reconstruction ?? 'RSS'}
				on:change={(e) => change('reconstruction', e.currentTarget.value)}
				><option>RSS</option><option>B1</option><option>SENSE</option><option>GRAPPA</option
				></select
			></label
		>
		{#if ['PMR', 'GPMR'].includes(setup.analysis_method)}
			<label
				>Pseudo replicas<input
					type="number"
					min="2"
					value={setup.pseudo_replica_count ?? 20}
					on:change={(e) => change('pseudo_replica_count', +e.currentTarget.value)}
				/></label
			>
		{/if}
	{/if}
</div>

<style>
	input:not([type='checkbox']),
	select {
		display: block;
		width: 100%;
		border: 1px solid #8885;
		border-radius: 0.65rem;
		padding: 0.5rem;
		background: transparent;
	}
	label {
		font-size: 0.875rem;
	}
</style>
