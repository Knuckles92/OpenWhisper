// REST client for the meeting server. Every endpoint authenticates with the
// page token (?token=); the server resolves host vs guest role from it.
import type {
  ExportFormat,
  MeetingStateDoc,
  Op,
  MeetingDetailResponse,
  MeetingRow,
  MeetingListResponse,
  AuditEvent,
  RegenerateTokensResponse,
  RerunInsightsResponse,
  RerunSpeakersResponse,
  SearchRow,
  Segment,
  SessionResponse,
  TranscriptPage,
} from './types';

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    let detail = '';
    try {
      const body = await res.text();
      try {
        const parsed = JSON.parse(body) as { detail?: unknown; message?: unknown };
        const serverMessage = parsed.detail ?? parsed.message;
        detail = typeof serverMessage === 'string' ? serverMessage : body;
      } catch {
        detail = body;
      }
    } catch {
      /* body unavailable */
    }
    throw new ApiError(res.status, detail || `HTTP ${res.status}`);
  }
  return (await res.json()) as T;
}

function qs(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') search.set(key, String(value));
  }
  return search.toString();
}

/** Normalize list-shaped responses that may arrive bare or wrapped. */
function asArray<T>(data: unknown, ...keys: string[]): T[] {
  if (Array.isArray(data)) return data as T[];
  if (data && typeof data === 'object') {
    for (const key of keys) {
      const value = (data as Record<string, unknown>)[key];
      if (Array.isArray(value)) return value as T[];
    }
  }
  return [];
}

export const api = {
  review(token: string, meetingId: string, op: Op): Promise<{ok: boolean; error?: string; state: MeetingStateDoc}> {
    return request(`/api/meetings/${encodeURIComponent(meetingId)}/review?${qs({token})}`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(op),
    });
  },
  session(token: string): Promise<SessionResponse> {
    return request<SessionResponse>(`/api/session?${qs({ token })}`);
  },

  transcriptPage(token: string, cursor?: string, limit = 500): Promise<TranscriptPage> {
    return request<TranscriptPage>(
      `/api/transcript?${qs({ token, cursor, limit })}`,
    );
  },

  meetingTranscriptPage(
    token: string,
    meetingId: string,
    cursor?: string,
    limit = 500,
    signal?: AbortSignal,
  ): Promise<TranscriptPage> {
    return request<TranscriptPage>(
      `/api/meetings/${encodeURIComponent(meetingId)}/transcript?${qs({ token, cursor, limit })}`,
      { signal },
    );
  },

  async segment(token: string, meetingId: string, segmentId: string, signal?: AbortSignal): Promise<Segment> {
    const data = await request<{ segment: Segment }>(
      `/api/meetings/${encodeURIComponent(meetingId)}/segments/${encodeURIComponent(segmentId)}?${qs({ token })}`,
      { signal },
    );
    return data.segment;
  },

  async meetings(token: string, options: {
    cursor?: string; limit?: number; query?: string; since?: string;
    hasDecisions?: boolean; hasActions?: boolean; needsAttention?: boolean;
    signal?: AbortSignal;
  } = {}): Promise<MeetingListResponse> {
    const data = await request<MeetingListResponse>(`/api/meetings?${qs({
      token, cursor: options.cursor, limit: options.limit ?? 50, q: options.query,
      since: options.since, has_decisions: options.hasDecisions ? 1 : undefined,
      has_actions: options.hasActions ? 1 : undefined,
      needs_attention: options.needsAttention ? 1 : undefined,
    })}`, { signal: options.signal });
    return { meetings: asArray<MeetingRow>(data, 'meetings', 'items'), next_cursor: data.next_cursor ?? null };
  },

  meeting(token: string, meetingId: string, options: {
    includeTranscript?: boolean; signal?: AbortSignal;
  } = {}): Promise<MeetingDetailResponse> {
    return request<MeetingDetailResponse>(
      `/api/meetings/${encodeURIComponent(meetingId)}?${qs({ token, include_transcript: options.includeTranscript === false ? 0 : 1 })}`,
      { signal: options.signal },
    );
  },

  meetingState(token: string, meetingId: string, signal?: AbortSignal): Promise<{ state: MeetingStateDoc }> {
    return request(`/api/meetings/${encodeURIComponent(meetingId)}/state?${qs({ token })}`, { signal });
  },

  renameMeeting(token: string, meetingId: string, title: string): Promise<unknown> {
    return request<unknown>(
      `/api/meetings/${encodeURIComponent(meetingId)}/rename?${qs({ token })}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title }),
      },
    );
  },

  /** Re-run the consolidation pass over a past meeting (host only, slow). */
  rerunInsights(token: string, meetingId: string): Promise<RerunInsightsResponse> {
    return request<RerunInsightsResponse>(
      `/api/meetings/${encodeURIComponent(meetingId)}/reinsights?${qs({ token })}`,
      { method: 'POST' },
    );
  },

  /** Re-run OpenAI speaker identification on a past meeting (host only). */
  rerunSpeakers(token: string, meetingId: string): Promise<RerunSpeakersResponse> {
    return request<RerunSpeakersResponse>(
      `/api/meetings/${encodeURIComponent(meetingId)}/respeakers?${qs({ token })}`,
      { method: 'POST' },
    );
  },

  deleteMeeting(token: string, meetingId: string): Promise<unknown> {
    return request<unknown>(`/api/meetings/${encodeURIComponent(meetingId)}?${qs({ token })}`, {
      method: 'DELETE',
    });
  },

  searchHistory(
    token: string,
    query: string,
    mode: 'keyword' | 'semantic',
    signal?: AbortSignal,
  ): Promise<{results: SearchRow[]; mode: string; message: string}> {
    return request(`/api/search?${qs({token, q: query, mode})}`, { signal });
  },

  exportUrl(token: string, fmt: ExportFormat, meetingId: string): string {
    return `/api/export/${fmt}?${qs({ token, meeting_id: meetingId })}`;
  },

  /** Ask for a report written to the host's own description (host only). */
  requestReport(token: string, meetingId: string, text: string): Promise<{
    ok: boolean; report_id: string | null; error?: string | null; state: MeetingStateDoc;
  }> {
    return request(`/api/meetings/${encodeURIComponent(meetingId)}/reports?${qs({ token })}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request: text }),
    });
  },

  /** Discard a report, including one stranded by an interrupted run. */
  deleteReport(token: string, meetingId: string, reportId: string): Promise<{
    ok: boolean; state: MeetingStateDoc;
  }> {
    return request(
      `/api/meetings/${encodeURIComponent(meetingId)}/reports/${encodeURIComponent(reportId)}?${qs({ token })}`,
      { method: 'DELETE' },
    );
  },

  reportDownloadUrl(token: string, meetingId: string, reportId: string): string {
    return `/api/meetings/${encodeURIComponent(meetingId)}/reports/${encodeURIComponent(reportId)}/download?${qs({ token })}`;
  },

  audioUrl(token: string, meetingId: string, revision?: string | number): string {
    return `/api/meetings/${encodeURIComponent(meetingId)}/audio?${qs({ token, revision })}`;
  },

  async events(token: string, beforeSeq?: number, signal?: AbortSignal): Promise<AuditEvent[]> {
    const data = await request<unknown>(
      `/api/events?${qs({ token, before_seq: beforeSeq })}`,
      { signal },
    );
    return asArray<AuditEvent>(data, 'events', 'items');
  },

  regenerateTokens(token: string): Promise<RegenerateTokensResponse> {
    return request<RegenerateTokensResponse>(
      `/api/meeting/tokens/regenerate?${qs({ token })}`,
      { method: 'POST' },
    );
  },

  requestNoteAdjustment(token: string, text: string): Promise<{
    ok: boolean; applied: number; rejected: number; error?: string | null;
  }> {
    return request(`/api/meeting/notes/request?${qs({ token })}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    });
  },

  endMeeting(token: string): Promise<unknown> {
    return request<unknown>(`/api/meeting/end?${qs({ token })}`, { method: 'POST' });
  },

  skipFinalization(token: string): Promise<{ ok: boolean; skipped?: boolean }> {
    return request<{ ok: boolean; skipped?: boolean }>(
      `/api/meeting/finalization/skip?${qs({ token })}`,
      { method: 'POST' },
    );
  },

  pauseMeeting(token: string): Promise<unknown> {
    return request<unknown>(`/api/meeting/pause?${qs({ token })}`, { method: 'POST' });
  },

  resumeMeeting(token: string): Promise<unknown> {
    return request<unknown>(`/api/meeting/resume?${qs({ token })}`, { method: 'POST' });
  },

  setCloud(token: string, enabled: boolean): Promise<unknown> {
    return request<unknown>(`/api/meeting/cloud?${qs({ token })}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
  },
};
