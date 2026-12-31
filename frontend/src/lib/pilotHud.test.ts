import { describe, expect, it } from 'vitest';
import {
  INITIAL_PILOT_META,
  applyPilotEvents,
  applyPilotStatus,
  formatProviderLabel,
  resolvePilotDiag,
  type PilotProviderStatus,
} from './pilotHud';

const DISCONNECTED_PROVIDER: PilotProviderStatus = {
  provider: 'omniroute',
  state: 'unreachable',
  connected: false,
  reachable: false,
  configured_model: 'nvidia/qwen/qwen4-35b-a3b',
  model_available: null,
  auth_required: null,
  auth_ok: null,
  message: 'OmniRoute is not reachable at http://127.0.0.1:20128.',
  hint: 'Start OmniRoute (omniroute --no-open) and click Check again.',
};

const CONNECTED_PROVIDER: PilotProviderStatus = {
  provider: 'omniroute',
  state: 'connected',
  connected: true,
  reachable: true,
  configured_model: 'nvidia/qwen/qwen4-35b-a3b',
  model_available: true,
  auth_required: false,
  auth_ok: true,
  message: 'OmniRoute is reachable and nvidia/qwen/qwen4-35b-a3b is available.',
  hint: '',
  latency_ms: 14,
};

describe('pilotHud state and backend integration helpers', () => {
  it('surfaces actionable provider error and configured model from /v1/ultron/pilot/status', () => {
    const meta = applyPilotStatus(INITIAL_PILOT_META, {
      on: true,
      running: false,
      phase: 'ready',
      active_model: '',
      provider: DISCONNECTED_PROVIDER,
    });

    expect(meta.providerConnected).toBe(false);
    expect(meta.model).toBe('nvidia/qwen/qwen4-35b-a3b');
    expect(meta.error).toBe(DISCONNECTED_PROVIDER.message);
    expect(meta.errorHint).toBe(DISCONNECTED_PROVIDER.hint);
    expect(formatProviderLabel(DISCONNECTED_PROVIDER, meta)).toBe('omniroute · unreachable');
  });

  it('preserves provider error, hint, and model across /v1/ultron/events polls', () => {
    const afterCheck = applyPilotStatus(INITIAL_PILOT_META, {
      on: true,
      running: false,
      phase: 'ready',
      provider: DISCONNECTED_PROVIDER,
    });

    // /v1/ultron/events returns empty pilot_error and pilot_model when no run has failed yet.
    const afterEventsPoll = applyPilotEvents(
      afterCheck,
      {
        pilot_on: true,
        pilot_phase: 'ready',
        pilot_running: false,
        pilot_step: 0,
        pilot_model: '',
        pilot_fallback: false,
        pilot_error: '',
        pilot_error_kind: '',
        pilot_error_hint: '',
        pilot_provider_connected: false,
      },
      DISCONNECTED_PROVIDER,
    );

    expect(afterEventsPoll.error).toBe(DISCONNECTED_PROVIDER.message);
    expect(afterEventsPoll.errorHint).toBe(DISCONNECTED_PROVIDER.hint);
    expect(afterEventsPoll.model).toBe('nvidia/qwen/qwen4-35b-a3b');
  });

  it('clears provider errors once Check verifies OmniRoute is connected', () => {
    const broken = applyPilotStatus(INITIAL_PILOT_META, {
      on: true,
      phase: 'ready',
      provider: DISCONNECTED_PROVIDER,
    });

    const recovered = applyPilotStatus(broken, {
      on: true,
      running: false,
      phase: 'ready',
      active_model: 'nvidia/qwen/qwen4-35b-a3b',
      last_error: '',
      last_error_kind: '',
      last_error_hint: '',
      provider: CONNECTED_PROVIDER,
    });

    expect(recovered.providerConnected).toBe(true);
    expect(recovered.error).toBe('');
    expect(recovered.errorHint).toBe('');
    expect(formatProviderLabel(CONNECTED_PROVIDER, recovered)).toBe('omniroute · connected');
  });

  it('tracks execution phase, current step, fallback model, and stop transition', () => {
    const running = applyPilotEvents(
      INITIAL_PILOT_META,
      {
        pilot_on: true,
        pilot_phase: 'executing',
        pilot_running: true,
        pilot_step: 3,
        pilot_model: 'qwen3.5:2b',
        pilot_fallback: true,
        pilot_provider_connected: true,
      },
      CONNECTED_PROVIDER,
    );

    expect(running.phase).toBe('executing');
    expect(running.step).toBe(3);
    expect(running.running).toBe(true);
    expect(running.fallback).toBe(true);
    expect(running.model).toBe('qwen3.5:2b');

    const stopped = applyPilotStatus(running, {
      on: true,
      running: false,
      phase: 'cancelled',
      step: 3,
      active_model: 'qwen3.5:2b',
      provider: CONNECTED_PROVIDER,
    });

    expect(stopped.running).toBe(false);
    expect(stopped.phase).toBe('cancelled');
    expect(stopped.step).toBe(3);
  });

  it('falls back to stats.provider diagnostics in resolvePilotDiag', () => {
    const diag = resolvePilotDiag(INITIAL_PILOT_META, DISCONNECTED_PROVIDER);
    expect(diag.error).toBe(DISCONNECTED_PROVIDER.message);
    expect(diag.hint).toBe(DISCONNECTED_PROVIDER.hint);
    expect(diag.model).toBe('nvidia/qwen/qwen4-35b-a3b');
  });

  it('surfaces unsupported desktop session summary and hint when provider is connected', () => {
    const meta = applyPilotStatus(INITIAL_PILOT_META, {
      on: false,
      running: false,
      phase: 'idle',
      provider: CONNECTED_PROVIDER,
      desktop: {
        session_type: 'wayland',
        desktop_backend: 'none',
        supported: false,
        partial: false,
        summary: 'Wayland session detected; native Wayland Pilot Mode desktop control is not supported yet.',
        hint: 'Log into an X11 session for Pilot Mode desktop automation.',
      },
    });
    expect(meta.error).toContain('Wayland');
    expect(meta.errorKind).toBe('desktop_wayland');
    expect(meta.errorHint).toContain('X11');

    const ready = applyPilotStatus(meta, {
      on: true,
      running: false,
      phase: 'ready',
      provider: CONNECTED_PROVIDER,
      desktop: {
        session_type: 'x11',
        desktop_backend: 'x11',
        supported: true,
        partial: true,
        summary: 'X11 Pilot Mode core is ready; optional capabilities missing: ocr.',
        hint: '',
      },
    });
    expect(ready.error).toBe('');
    expect(ready.errorKind).toBe('');
    expect(ready.desktopNote).toContain('optional capabilities missing: ocr');
  });

  it('tracks paused and resumed states across events and status updates', () => {
    const paused = applyPilotEvents(
      INITIAL_PILOT_META,
      {
        pilot_on: true,
        pilot_running: true,
        pilot_paused: true,
        pilot_phase: 'paused',
        pilot_step: 2,
        pilot_provider_connected: true,
      },
      CONNECTED_PROVIDER,
    );
    expect(paused.running).toBe(true);
    expect(paused.paused).toBe(true);
    expect(paused.phase).toBe('paused');

    const resumed = applyPilotStatus(paused, {
      on: true,
      running: true,
      paused: false,
      phase: 'executing',
      step: 2,
      provider: CONNECTED_PROVIDER,
    });
    expect(resumed.running).toBe(true);
    expect(resumed.paused).toBe(false);
    expect(resumed.phase).toBe('executing');

    const stopped = applyPilotStatus(paused, {
      on: true,
      running: false,
      paused: false,
      phase: 'cancelled',
      step: 2,
      provider: CONNECTED_PROVIDER,
    });
    expect(stopped.running).toBe(false);
    expect(stopped.paused).toBe(false);
  });
});
