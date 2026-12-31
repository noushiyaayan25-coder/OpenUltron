export interface PilotProviderStatus {
  provider: string;
  state: string;
  connected: boolean;
  reachable: boolean;
  configured_model: string;
  model_available: boolean | null;
  auth_required: boolean | null;
  auth_ok: boolean | null;
  message: string;
  hint: string;
  latency_ms?: number;
}

export interface PilotDesktopCaps {
  session_type?: string;
  desktop_backend?: string;
  supported?: boolean;
  partial?: boolean;
  summary?: string;
  hint?: string;
}

export interface PilotStatusPayload {
  on?: boolean;
  running?: boolean;
  paused?: boolean;
  phase?: string;
  status?: string;
  step?: number;
  active_model?: string;
  fallback_used?: boolean;
  last_error?: string;
  last_error_kind?: string;
  last_error_hint?: string;
  provider?: PilotProviderStatus | null;
  desktop?: PilotDesktopCaps | null;
}

export interface PilotEventsPayload {
  pilot_on?: boolean;
  pilot_status?: string;
  pilot_phase?: string;
  pilot_running?: boolean;
  pilot_paused?: boolean;
  pilot_step?: number;
  pilot_model?: string;
  pilot_fallback?: boolean;
  pilot_error?: string;
  pilot_error_kind?: string;
  pilot_error_hint?: string;
  pilot_provider_connected?: boolean | null;
}

export interface PilotHudMeta {
  phase: string;
  running: boolean;
  paused: boolean;
  step: number;
  model: string;
  fallback: boolean;
  error: string;
  errorKind: string;
  errorHint: string;
  providerConnected: boolean | null;
  desktopNote: string;
}

export const INITIAL_PILOT_META: PilotHudMeta = {
  phase: 'idle',
  running: false,
  paused: false,
  step: 0,
  model: '',
  fallback: false,
  error: '',
  errorKind: '',
  errorHint: '',
  providerConnected: null,
  desktopNote: '',
};

/** Apply a response from GET /v1/ultron/pilot/status or stats.pilot + stats.provider. */
export function applyPilotStatus(
  prev: PilotHudMeta,
  d: PilotStatusPayload,
): PilotHudMeta {
  const provider = d.provider ?? undefined;
  const providerConnected =
    typeof provider?.connected === 'boolean' ? provider.connected : prev.providerConnected;
  const providerFailed = provider ? !provider.connected : providerConnected === false;
  const desktopUnsupported =
    d.desktop && d.desktop.supported === false ? d.desktop : undefined;
  const desktopNote =
    d.desktop && d.desktop.supported === true && d.desktop.partial === true && d.desktop.summary
      ? d.desktop.summary
      : d.desktop && d.desktop.supported === true
        ? ''
        : prev.desktopNote;

  const error =
    d.last_error ||
    (provider && !provider.connected && provider.message ? provider.message : '') ||
    (desktopUnsupported?.summary ? desktopUnsupported.summary : '') ||
    (providerFailed && !d.last_error ? prev.error : '');
  const errorKind =
    d.last_error_kind ||
    (provider && !provider.connected ? provider.state || '' : '') ||
    (desktopUnsupported
      ? `desktop_${desktopUnsupported.session_type || 'unsupported'}`
      : '') ||
    (providerFailed && !d.last_error_kind ? prev.errorKind : '');
  const errorHint =
    d.last_error_hint ||
    (provider && !provider.connected ? provider.hint || '' : '') ||
    (desktopUnsupported?.hint ? desktopUnsupported.hint : '') ||
    (providerFailed && !d.last_error_hint ? prev.errorHint : '');

  const running = !!d.running;
  const paused = running && (typeof d.paused === 'boolean' ? d.paused : d.phase === 'paused');

  return {
    phase: d.phase || (d.on ? 'ready' : 'idle'),
    running,
    paused,
    step: d.step || 0,
    model: d.active_model || provider?.configured_model || prev.model,
    fallback: !!d.fallback_used,
    error,
    errorKind,
    errorHint,
    providerConnected,
    desktopNote,
  };
}

/**
 * Merge a 4s /v1/ultron/events poll without clobbering provider-level
 * diagnostics or configured model names when no Pilot run error is set.
 */
export function applyPilotEvents(
  prev: PilotHudMeta,
  d: PilotEventsPayload,
  provider?: PilotProviderStatus | null,
): PilotHudMeta {
  const connected =
    typeof d.pilot_provider_connected === 'boolean'
      ? d.pilot_provider_connected
      : typeof provider?.connected === 'boolean'
        ? provider.connected
        : prev.providerConnected;

  const providerDisconnected = connected === false;
  const fallbackErr = provider && !provider.connected ? provider.message : prev.error;
  const fallbackKind = provider && !provider.connected ? provider.state : prev.errorKind;
  const fallbackHint = provider && !provider.connected ? provider.hint : prev.errorHint;
  const running = !!d.pilot_running;
  const paused =
    running && (typeof d.pilot_paused === 'boolean' ? d.pilot_paused : d.pilot_phase === 'paused');

  return {
    phase: d.pilot_phase || (d.pilot_on ? 'ready' : 'idle'),
    running,
    paused,
    step: d.pilot_step || 0,
    model: d.pilot_model || provider?.configured_model || prev.model,
    fallback: !!d.pilot_fallback,
    error: d.pilot_error || (providerDisconnected ? fallbackErr : ''),
    errorKind: d.pilot_error_kind || (providerDisconnected ? fallbackKind : ''),
    errorHint: d.pilot_error_hint || (providerDisconnected ? fallbackHint : ''),
    providerConnected: connected,
    desktopNote: prev.desktopNote,
  };
}

/** Format the System card Provider row from verified diagnostics or Pilot meta. */
export function formatProviderLabel(
  provider: PilotProviderStatus | null | undefined,
  meta: PilotHudMeta,
): string {
  if (provider) {
    return provider.connected
      ? `${provider.provider} · connected`
      : `${provider.provider} · ${provider.state.replace(/_/g, ' ')}`;
  }
  if (meta.providerConnected === true) return 'connected';
  if (meta.providerConnected === false) {
    return (meta.errorKind || 'unavailable').replace(/_/g, ' ');
  }
  return 'unverified';
}

/** Resolve the best diagnostic error + hint for the Pilot HUD bar. */
export function resolvePilotDiag(
  meta: PilotHudMeta,
  provider?: PilotProviderStatus | null,
): { error: string; hint: string; model: string } {
  const error =
    meta.error || (provider && !provider.connected ? provider.message || '' : '');
  const hint =
    meta.errorHint || (provider && !provider.connected ? provider.hint || '' : '');
  const model = meta.model || provider?.configured_model || '';
  return { error, hint, model };
}
