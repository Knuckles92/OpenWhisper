import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api';
import type { AgentActivityRecord, AuditEvent } from '../types';

interface ActivityPaneProps {
  token: string;
  onUndo: (seq: number) => Promise<boolean>;
  onHide: () => void;
  refreshKey: number;
  cloudEnabled: boolean;
  intelligenceOnline: boolean;
  meetingStatus: string;
  finalizationStatus?: string | null;
  finalizationMessage?: string | null;
  /** Live agent ticks, newest first. Never persisted — see the audit list below. */
  agentActivity?: AgentActivityRecord[];
}

/** Ticks shown under the current one. */
const LIVE_SCROLLBACK = 7;

/** How often relative tick times are refreshed while the strip is visible. */
const LIVE_CLOCK_MS = 10_000;

const CARD_NAMES: Record<string, string> = {
  key_points: 'key point',
  decisions: 'decision',
  action_items: 'action item',
  risks: 'risk or disagreement',
  timeline: 'timeline moment',
  user_notes: 'note',
};

function textValue(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function eventDetail(event: AuditEvent): string | null {
  const payload = event.payload ?? {};
  const set = payload.set && typeof payload.set === 'object'
    ? payload.set as Record<string, unknown>
    : {};
  return textValue(payload.text)
    ?? textValue(set.text)
    ?? textValue(payload.answer_text)
    ?? textValue(payload.display_name);
}

function eventDescription(event: AuditEvent): string {
  const payload = event.payload ?? {};
  const card = CARD_NAMES[String(payload.card ?? '')] ?? 'insight';
  const descriptions: Record<string, string> = {
    add_item: `Captured a ${card}`,
    update_item: `Refined a ${card}`,
    remove_item: 'Removed an outdated insight',
    set_topic: 'Updated the conversation topic',
    set_rolling_summary: 'Refreshed the meeting summary',
    upsert_participant: 'Identified a speaker',
    suggest_participant_name: 'Suggested a speaker name',
    ask_question: 'Raised a question to revisit',
    resolve_question: 'Resolved a question from the conversation',
    revise_segment_text: 'Polished a transcript passage',
    pin_item: 'Pinned an insight',
    unpin_item: 'Unpinned an insight',
    confirm_item: 'Confirmed an insight',
    answer_question: 'Answered a question',
    review_begin: 'Started insight review',
    review_unavailable: 'Insight review is unavailable',
    review_finish: 'Checked insights for uncertainty',
    review_answer: 'Clarified an insight and its notes',
    review_skip: 'Skipped an insight question',
    review_reopen: 'Reopened an insight question',
    dismiss_question: 'Dismissed a question',
    reopen_question: 'Reopened a question',
    rename_participant: 'Renamed a participant',
    reassign_segment_speaker: 'Corrected a speaker',
    set_title: 'Renamed the meeting',
    set_meeting_intent: 'Updated the meeting brief',
    set_cloud_enabled: 'Changed AI insights',
  };
  if (event.action.startsWith('undo:')) return 'Undid an earlier change';
  return descriptions[event.action] ?? event.action.replace(/_/g, ' ');
}

function actorLabel(event: AuditEvent): string {
  if (event.actor_type === 'agent') return 'Agent';
  if (event.actor_type === 'system') return 'System';
  if (event.actor_type === 'host') return 'Host';
  return 'Participant';
}

function relativeTime(value: string): string {
  const timestamp = new Date(value).getTime();
  if (!Number.isFinite(timestamp)) return '';
  const seconds = Math.max(0, Math.round((Date.now() - timestamp) / 1000));
  if (seconds < 45) return 'just now';
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return new Date(value).toLocaleDateString();
}

/** Live ticks land seconds apart, so they need finer grain than relativeTime. */
function tickTime(value: string): string {
  const timestamp = new Date(value).getTime();
  if (!Number.isFinite(timestamp)) return '';
  const seconds = Math.max(0, Math.round((Date.now() - timestamp) / 1000));
  if (seconds < 5) return 'now';
  if (seconds < 60) return `${seconds}s ago`;
  return relativeTime(value);
}

/** Tick kinds that read as a warning or a wrap-up rather than work in flight. */
const TICK_TONES: Record<string, string> = {
  retry: 'offline',
  settled: 'complete',
};

const PASS_LABELS: Record<string, string> = {
  cards: 'insights pass',
  notes: 'notes pass',
  polish: 'polish pass',
  consolidation: 'final report',
};

/**
 * Stable key for a tick. Host timestamps carry microseconds, so two ticks
 * never share one, and the key survives newer ticks arriving above it.
 */
function tickKey(tick: AgentActivityRecord): string {
  return `${tick.ts}|${tick.kind}|${tick.tool}`;
}

/** True while an agent could still be working, so an empty strip is expected. */
function isLiveMeeting(status: string): boolean {
  return status === 'active' || status === 'paused' || status === 'ending';
}

/**
 * Dot tone for the newest tick, reusing the `.agent-status-dot` vocabulary.
 * Only a live meeting gets the breathing "online" dot — replaying ticks after
 * the meeting ends must not look like a model still at work.
 */
function liveDotTone(tick: AgentActivityRecord | undefined, meetingStatus: string): string {
  if (!tick) return 'paused';
  if (!isLiveMeeting(meetingStatus)) return 'complete';
  return TICK_TONES[tick.kind] ?? 'online';
}

export default function ActivityPane({
  token,
  onUndo,
  onHide,
  refreshKey,
  cloudEnabled,
  intelligenceOnline,
  meetingStatus,
  finalizationStatus = null,
  finalizationMessage = null,
  agentActivity = [],
}: ActivityPaneProps) {
  const [expanded, setExpanded] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [hasMore, setHasMore] = useState(true);
  const [undoingSeq, setUndoingSeq] = useState<number | null>(null);
  const [, setClock] = useState(0);
  const fetchControllerRef = useRef<AbortController | null>(null);
  const loadedRefreshKeyRef = useRef<number | null>(null);

  // ``paged`` is false for the quiet refresh of the newest page, which must
  // keep the older pages already loaded and what is known about more.
  const mergeEvents = useCallback((rows: AuditEvent[], reset: boolean, paged = true) => {
    setEvents((current) => {
      const bySeq = new Map((reset ? [] : current).map((event) => [event.seq, event]));
      for (const event of rows) bySeq.set(event.seq, event);
      return [...bySeq.values()].sort((a, b) => b.seq - a.seq);
    });
    if (paged) setHasMore(rows.length === 100);
  }, []);

  const loadLatest = useCallback(async (quiet = false) => {
    fetchControllerRef.current?.abort();
    const controller = new AbortController();
    fetchControllerRef.current = controller;
    if (!quiet) setLoading(true);
    setError(null);
    try {
      const rows = await api.events(token, undefined, controller.signal);
      if (controller.signal.aborted) return;
      mergeEvents(rows, !quiet, !quiet);
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : 'Failed to load agent activity');
      }
    } finally {
      if (!controller.signal.aborted && !quiet) setLoading(false);
    }
  }, [mergeEvents, token]);

  const loadOlder = async () => {
    const beforeSeq = events[events.length - 1]?.seq;
    if (beforeSeq == null) return;
    fetchControllerRef.current?.abort();
    const controller = new AbortController();
    fetchControllerRef.current = controller;
    setLoading(true);
    setError(null);
    try {
      const rows = await api.events(token, beforeSeq, controller.signal);
      if (controller.signal.aborted) return;
      mergeEvents(rows, false);
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : 'Failed to load older activity');
      }
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const undoEvent = async (seq: number) => {
    if (undoingSeq !== null) return;
    setUndoingSeq(seq);
    try {
      if (await onUndo(seq)) {
        setEvents((current) => current.map((item) => (
          item.seq === seq ? { ...item, undoable: false } : item
        )));
      }
    } catch {
      // The shared mutation banner reports the error; leave Undo available.
    } finally {
      setUndoingSeq(null);
    }
  };

  // Defer /api/events until the drawer is actually opened; abort on collapse/unmount.
  useEffect(() => {
    if (!expanded) {
      fetchControllerRef.current?.abort();
      loadedRefreshKeyRef.current = null;
      return undefined;
    }
    loadedRefreshKeyRef.current = refreshKey;
    void loadLatest();
    return () => {
      fetchControllerRef.current?.abort();
    };
  }, [expanded, loadLatest]);

  useEffect(() => {
    if (!expanded || refreshKey <= 0 || loadedRefreshKeyRef.current === refreshKey) return undefined;
    const timer = window.setTimeout(() => {
      loadedRefreshKeyRef.current = refreshKey;
      void loadLatest(true);
    }, 450);
    return () => window.clearTimeout(timer);
  }, [expanded, loadLatest, refreshKey]);

  const agentEvents = useMemo(
    () => events.filter((event) => event.actor_type === 'agent'),
    [events],
  );
  const visibleEvents = showAll ? events : agentEvents;
  const latestAgentEvent = agentEvents[0];

  const latestTick = agentActivity[0];
  const scrollback = agentActivity.slice(1, 1 + LIVE_SCROLLBACK);
  // The archive dashboard has no live agent: an empty strip there would read as
  // a stalled model rather than as history.
  const showLiveStrip = agentActivity.length > 0 || isLiveMeeting(meetingStatus);
  const liveTone = liveDotTone(latestTick, meetingStatus);
  const passLabel = latestTick ? PASS_LABELS[latestTick.pass_kind] : undefined;

  // Ticks arrive seconds apart, but a quiet agent would otherwise leave "now"
  // frozen on screen, so the relative times get their own slow clock.
  const runClock = expanded && showLiveStrip && agentActivity.length > 0;
  useEffect(() => {
    if (!runClock) return undefined;
    const timer = window.setInterval(() => setClock((n) => n + 1), LIVE_CLOCK_MS);
    return () => window.clearInterval(timer);
  }, [runClock]);

  let statusText = 'Watching the conversation';
  let statusTone = 'online';
  const finalMsg = (finalizationMessage || '').trim();
  // Never infer review completion solely from meetingStatus === 'ended'.
  if (finalizationStatus === 'running') {
    statusText = finalMsg || 'Wrapping up final insights.';
    statusTone = 'online';
  } else if (finalizationStatus === 'completed') {
    statusText = finalMsg || 'Session review complete.';
    statusTone = 'complete';
  } else if (finalizationStatus === 'disabled') {
    statusText = finalMsg || 'AI insights were off for this meeting.';
    statusTone = 'paused';
  } else if (finalizationStatus === 'unavailable' || finalizationStatus === 'failed') {
    statusText =
      finalMsg ||
      (finalizationStatus === 'failed'
        ? 'Final insights failed.'
        : 'Final insights unavailable.');
    statusTone = 'offline';
  } else if (meetingStatus === 'ending') {
    statusText = 'Finishing transcription…';
  } else if (meetingStatus === 'ended' || meetingStatus === 'needs_recovery') {
    statusText = cloudEnabled
      ? 'Meeting ended — waiting for finalization status.'
      : 'Meeting ended.';
    statusTone = 'complete';
  } else if (!cloudEnabled) {
    statusText = 'Paused — AI insights are off';
    statusTone = 'paused';
  } else if (!intelligenceOnline) {
    statusText = 'Offline — the transcript is still running';
    statusTone = 'offline';
  }

  return (
    <section className={`agent-activity no-print ${expanded ? 'expanded' : 'collapsed'}`} aria-label="Agent activity">
      <div className="agent-activity-summary">
        <button
          type="button"
          className="agent-activity-toggle"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          <span className={`agent-status-dot ${statusTone}`} aria-hidden="true" />
          <span className="agent-activity-copy">
            <span className="agent-activity-title">
              Agent activity
              <span className="agent-activity-count">
                {agentEvents.length ? `${agentEvents.length} recent` : 'No updates yet'}
              </span>
            </span>
            <span className="agent-activity-status">{statusText}</span>
            {!expanded && latestTick && (
              <span className={`agent-activity-live ${liveTone}`} title={latestTick.label}>
                {latestTick.label}
              </span>
            )}
            {!expanded && latestAgentEvent && (
              <span className="agent-activity-latest">
                Latest: {eventDescription(latestAgentEvent)}
              </span>
            )}
          </span>
          <span className="agent-activity-chevron" aria-hidden="true">⌄</span>
        </button>
        <button
          type="button"
          className="agent-activity-hide"
          aria-label="Hide agent activity"
          title="Hide agent activity"
          onClick={onHide}
        >
          ×
        </button>
      </div>

      {expanded && (
        <div className="agent-activity-body">
          {showLiveStrip && (
            <div
              className={`agent-live${latestTick ? '' : ' idle'}`}
              aria-label="Live model activity"
              role="status"
              aria-live="polite"
              aria-atomic="true"
            >
              <div className="agent-live-now">
                <span className={`agent-status-dot ${liveTone}`} aria-hidden="true" />
                <span className="agent-live-label" title={latestTick?.label}>
                  {latestTick ? latestTick.label : 'No model activity yet.'}
                </span>
                {passLabel && <span className="agent-live-pass">{passLabel}</span>}
                {latestTick?.tool && <span className="agent-live-tool">{latestTick.tool}</span>}
                {latestTick && (
                  <span
                    className="agent-live-time"
                    title={new Date(latestTick.ts).toLocaleTimeString()}
                  >
                    {tickTime(latestTick.ts)}
                  </span>
                )}
              </div>

              {scrollback.length > 0 && (
                <ol className="agent-live-log">
                  {scrollback.map((tick) => (
                    <li className="agent-live-tick" key={tickKey(tick)}>
                      <span className="agent-live-tick-mark" aria-hidden="true" />
                      <span className="agent-live-tick-label" title={tick.label}>
                        {tick.label}
                      </span>
                      {tick.tool && <span className="agent-live-tool">{tick.tool}</span>}
                      <span
                        className="agent-live-time"
                        title={new Date(tick.ts).toLocaleTimeString()}
                      >
                        {tickTime(tick.ts)}
                      </span>
                    </li>
                  ))}
                </ol>
              )}
            </div>
          )}

          <div className="agent-activity-toolbar">
            <div className="activity-filter" role="group" aria-label="Activity filter">
              <button
                type="button"
                className={!showAll ? 'selected' : ''}
                onClick={() => setShowAll(false)}
              >
                Agent only
              </button>
              <button
                type="button"
                className={showAll ? 'selected' : ''}
                onClick={() => setShowAll(true)}
              >
                All changes
              </button>
            </div>
            <button type="button" className="activity-refresh" disabled={loading} onClick={() => void loadLatest()}>
              {loading ? 'Refreshing…' : 'Refresh'}
            </button>
          </div>

          {error && <div className="activity-error" role="alert">{error}</div>}
          {visibleEvents.length === 0 ? (
            <p className="agent-activity-empty">
              {cloudEnabled
                ? 'The agent has not changed the meeting insights yet.'
                : 'Turn on AI notes when you want an agent to follow the conversation.'}
            </p>
          ) : (
            <ol className="activity-list">
              {visibleEvents.map((event) => {
                const detail = eventDetail(event);
                return (
                  <li className="activity-entry" key={event.seq}>
                    <span className={`activity-entry-mark ${event.actor_type}`} aria-hidden="true" />
                    <div className="activity-entry-content">
                      <div className="activity-entry-heading">
                        <strong>{eventDescription(event)}</strong>
                        <span title={new Date(event.ts).toLocaleString()}>{relativeTime(event.ts)}</span>
                      </div>
                      {detail && <p>{detail}</p>}
                      <div className="activity-entry-meta">
                        <span>{actorLabel(event)}</span>
                        {event.undoable && (
                          <button
                            type="button"
                            disabled={undoingSeq !== null}
                            onClick={() => void undoEvent(event.seq)}
                          >
                            {undoingSeq === event.seq ? 'Undoing…' : 'Undo'}
                          </button>
                        )}
                      </div>
                    </div>
                  </li>
                );
              })}
            </ol>
          )}

          {showAll && hasMore && events.length > 0 && (
            <button type="button" className="activity-load-more" disabled={loading} onClick={() => void loadOlder()}>
              {loading ? 'Loading…' : 'Load older activity'}
            </button>
          )}
        </div>
      )}
    </section>
  );
}
