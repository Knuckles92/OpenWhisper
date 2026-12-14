# OpenWhisper MCP Tool, Event & Permission Reference

All tools run over the authenticated Streamable HTTP endpoint (default
`http://127.0.0.1:8767/mcp`, or the host's Tailscale URL). Check
`get_capabilities` before calling any permission-gated tool.

## 1. Status, Search & History Retrieval (Baseline Read-Only)

Always available while MCP is enabled. Never deletes history, edits transcript
text, or returns raw audio files.

| Tool | Purpose |
| --- | --- |
| `get_status` | Verify history DB availability, `host_name`, read-only status, paired `clients` (with `meeting_intelligence` flags), and `capabilities` |
| `get_capabilities` | Exact map of enabled action permissions, `mcp_events`, and writable setting keys |
| `get_history_digest` | Fetch a chronological batch of dictations, meetings, and (if allowed) walkthroughs with text + annotations; supports `only_unannotated=true` |
| `search_history` | Literal substring search across dictations, meeting titles, meeting speech, and local `R-001`/`U-001`/`M-001` refs (`since`/`before` require timezone, e.g. `2026-11-25T00:00:00Z`). Does not search generated insights |
| `list_transcriptions` | Paginated quick records (`R-001`) & uploads (`U-001`), newest first (`q` matches text, title, source, or `R-001`/`U-001` ref) |
| `get_transcription` | Full cleaned/raw text, `ref`, and source metadata; accepts UUID, `R-001`, `U-001`, or `latest` (use `get_record_annotation` or `get_history_digest` for notes/tags) |
| `list_meetings` | Paginated meetings, newest first with `ref` (`M-001`), `display_title`, `duration_s`, `segment_count`, and `preview` (`q` matches title, generated topic, or `M-001` ref; use `search_history` for speech) |
| `get_meeting` | Meeting metadata (`ref`, `display_title`, `preview`, `duration_s`, status, origin); accepts `m_...`, `M-001`, `#001`, `latest`, or `active` |
| `list_meeting_segments` | Transcript segments in speaking order (`start_s` inclusive, `end_s` exclusive, in seconds); accepts `m_...`, `M-001`, `latest`, or `active` |
| `get_meeting_segment` | Resolve one evidence segment ID (`sg_...`) to exact speaker, timestamps, and text (accepts `M-001`, `latest`, `active`, or `m_...`) |
| `get_meeting_insights` | Saved summary, key points, decisions, action items, questions, and custom reports from SQLite (accepts `M-001`, `latest`, `active`, or `m_...`). **Strips Jev fields** (`live_highlights`, `citation_check`, `voice_feedback`, `insight_review`, and question `suggested_answer`/`confidence`) — use live tools below for those |
| `get_record_annotation` | Read agent summary, notes, tags, and `external_refs` for a transcription (`R-001`/`U-001`), meeting (`M-001`), or walkthrough (`W-001`) |
| `list_annotations` | Browse annotated records filtered by `record_kind`, `tag`, `external_system`, or `q` |
| `list_tags` | List all tags currently used on saved records with counts |

For saved links, keep canonical IDs and the source device. Within a database,
deleted local R, U and M references remain reserved. If a lookup fails, report
the missing record. Do not substitute a newer one.

For meeting evidence, search matches either wording. Check `matched_field`
and resolve the segment. Use `corrected_text` when available, preserve `text`
for the original wording and check `is_corrected` and `state_seq` before
reusing a quote. Action items use `data.due_date` for agreed deadlines.
Preserve relative wording and leave missing dates unset.

### Multi-Computer Parameters
- `include_remote=true`: include copies stored on this host for paired computers.
- `include_clients=true`: also query online paired clients that opted into history sharing.
- `device_id`: scope a list/search to one client, route a detail read (`get_transcription`, `get_meeting`, `list_meeting_segments`, `get_meeting_segment`, `get_meeting_insights`), or target a paired client's live meeting via Meeting Intelligence tools (`get_meeting_live_state`, `get_meeting_dashboard_state`, `get_meeting_intelligence_context`, `patch_meeting_state`, `report_meeting_agent_activity`, `complete_meeting_note_adjustment`, `complete_meeting_finalization`, `submit_meeting_custom_report`).

### Choosing the Right Meeting Read Tool

| Tool | Best for | Jev / Fast Judgments fields included |
| --- | --- | --- |
| `get_meeting_live_state` | Cheap polling of active/paused/finalizing status, `elapsed_s`, capture/AI health, scheduler & finalization steps, plus `host_name`, `meeting_intelligence_enabled`, and `remote_meetings` from online paired clients (accepts `device_id`) | `live_highlights_status`, `counts.live_highlights`, `counts.open_questions` |
| `get_meeting_dashboard_state` | Full dashboard snapshot for the active meeting or any saved `meeting_id` (local or paired client via `device_id`) | **Everything**: `state.live_highlights`, `state.live_highlights_status`, per-item `citation_check`, full `questions` (incl. radar `suggested_answer`/`confidence`), `voice_feedback`, and post-meeting `insight_review` + `item.review` |
| `get_meeting_intelligence_context` | Single-round-trip live/finalization agent loop (compact dashboard + corrected incremental segments + pending note requests; accepts `device_id` for paired clients) | `dashboard.live_highlights`, per-item `citation_check` + `author_type`/`author_id`/`protected`, `questions.open` & `recent_closed` (omits `live_highlights_status`, `voice_feedback`, `insight_review`) |
| `get_meeting_insights` | History API / paired remote client reads (`include_remote` / `device_id`) | **Minimal**: saved cards/questions/reports only; strips `live_highlights`, `citation_check`, `voice_feedback`, `insight_review`, and `suggested_answer` |

## 2. Organizing History & Agent Notes

| Tool | Permission in Settings → API & MCP | Notes |
| --- | --- | --- |
| `retitle_transcription` | **Rename dictations** (`retitle_transcriptions`) | 1–200 chars; local only; accepts UUID, `R-001`, `U-001`, or `latest`; preserves `source_name` & text |
| `retitle_meeting` | **Rename finished meetings** (`retitle_meetings`) | 1–200 chars; finished local meetings only (use `update_live_meeting` for active meetings) |
| `set_record_annotation` | **Attach agent notes & tags** (`manage_annotations`) | Attach/merge `summary`, `notes`, `tags`, `external_refs`, `author` on any local transcription, meeting, or walkthrough |
| `delete_record_annotation` | **Attach agent notes & tags** (`manage_annotations`) | Remove an annotation without touching the record |
| `organize_records` | Requires each item's matching permission (`retitle_*` and/or `manage_annotations`) | Batch-update up to 25 local records in one call; supports `dry_run=true` |

## 3. Preferences

| Tool | Permission | Notes |
| --- | --- | --- |
| `get_settings` | **Read app preferences** (`settings_access`) | Returns exact keys, valid choices, bounds, current values, effect timing, and `writable` flags |
| `update_settings` | **Read app preferences** + per-key checkbox | Atomic transaction; returns `updated`, `previous`, and `restore`. Pass `{"ui_theme": null}` to clear a theme override and inherit the desktop default |

Supported preference groups in `get_settings`: **Dictation**, **Appearance**,
**Personalization**, **Cleanup** (custom cleanup prompt is excluded on purpose),
**Walkthroughs**, **Meetings** (includes the 5 per-feature Fast Judgments
switches `typesafe_citations_enabled`, `typesafe_topic_shift_enabled`,
`typesafe_question_radar_enabled`, `typesafe_highlights_enabled`,
`typesafe_voice_commands_enabled`, plus report views and post-meeting toggles;
the master Fast Judgments switch, judge route/provider, and API keys are never
exposed), **History**, and **Updates**.

## 4. Walkthroughs & Screenshots

| Tool | Permission | Notes |
| --- | --- | --- |
| `list_walkthroughs` | **Read saved walkthroughs** (`read_walkthroughs`) | Lists `W-001` references, folder IDs, timestamps, shot counts, write-up status, and annotation indicators |
| `get_walkthrough` | **Read saved walkthroughs** (`read_walkthroughs`) | Pass `ref="W-001"`, `"#001"`, `"latest"`, or folder ID; optional `spoken=true`, `include_images=true` (bounded PNGs) |
| `start_walkthrough`, `finish_walkthrough`, `cancel_walkthrough`, `set_walkthrough_paused` | **Control walkthroughs & screenshots** (`control_walkthroughs`) | Lifecycle control; `start_walkthrough` accepts `snap_mode` (`region`, `window`, `screen`, `delayed`) and `auto_mode` |
| `snap_walkthrough`, `choose_walkthrough_snap_mode`, `edit_walkthrough_shots` | **Control walkthroughs & screenshots** (`control_walkthroughs`) | Capture screenshots, change capture mode, or `undo` / `remove` / `move` (`step: -1 \| 1`) shots in the active walkthrough |
| `run_walkthrough_writeup` | **Control walkthroughs & screenshots** (`control_walkthroughs`) | Generate or re-run a saved walkthrough's AI write-up (`ref`, optional `style`) |
| `take_screenshot` | **Control walkthroughs & screenshots** (`control_walkthroughs`) | Take a standalone annotated screenshot outside a walkthrough |

## 5. Personalization & Learned Cleanup Rules

Read tools (`get_personalization_summary`, `list_dictionary`, `list_snippets`,
`list_cleanup_rules`, `get_app_styles`, `list_walkthrough_styles`, `list_languages`,
`list_profiles`, `list_transforms`) require no extra write switch.

- **Manage dictionary, snippets & styles** (`manage_personalization`):
  - Dictionary: `add_dictionary_term`, `bulk_add_dictionary_terms` (up to 50, `dry_run`), `remove_dictionary_term`
  - Snippets: `upsert_snippet`, `bulk_upsert_snippets` (up to 20, `dry_run`, `skip_existing`), `delete_snippet`
  - App styles: `set_app_style_tone` (`email|work|personal|other` → `formal|casual|very_casual`), `set_app_style_override`, `remove_app_style_override`
  - Walkthrough styles: `upsert_walkthrough_style`, `delete_walkthrough_style`
  - Languages & profiles: `set_active_language` (`""` resets to engine default), `set_quick_record_profile` (`""` clears)
- **Manage learned cleanup rules** (`manage_cleanup_rules`):
  - `add_cleanup_rule` (1–500 chars, supports `dry_run=true`), `update_cleanup_rule` (0-based `index`), `remove_cleanup_rule` (by `index` or exact `rule` text)
- **Built-in MCP Prompts**:
  - `personalize_from_context(focus?)` — seed dictionary, snippets, and styles from current chat/project context.
  - `personalize_from_history(limit?)` — mine recent dictations and meetings for mishearings and recurring vocabulary.

## 6. Live Recording, Actions, Transforms & Notices

- **Live read** (no write switch): `get_live_state`, `list_actions`, `list_profiles`, `list_transforms`
- **Run actions** (`run_actions`):
  - `run_action(action_id, text)` — runs a saved action on 1–20,000 chars and returns `job_id` (outcome arrives as `action.ran`). Agent hotkey / Claude Code channel actions also require **Send words to my coding agents** (`agent_prompts`).
  - `run_transform(transform_id, text)` — runs a saved text transform and returns the transformed `text`.
  - `notify_user(text, title?)` — shows a short desktop notice near the pointer (1–500 chars).
- **Start recordings** (`control_recording`):
  - `start_dictation(action_id?, profile_id?, route=false)` — starts mic recording for normal dictation, a saved action, a cleanup profile, or voice routing (routing to an agent/channel action also needs `agent_prompts`).
  - `stop_dictation`, `cancel_dictation`

## 7. Live Meeting Control & Meeting Intelligence

- **Live read** (no write switch; all accept optional `device_id` for online paired clients): `get_meeting_live_state`, `get_meeting_dashboard_state`, `get_meeting_intelligence_context`
- **Control Meeting Mode** (`control_meetings`):
  - Lifecycle: `start_meeting(title?, cloud?)`, `pause_meeting`, `resume_meeting`, `end_meeting`, `background_meeting`, `retry_meeting_finalization(step="failed|all|redecode|speaker_id|polish|insights|report", meeting_id?)`, `manage_recovered_meeting(meeting_id, action="finalize|discard")`, `open_meeting_view(meeting_id?, view="dashboard|report")`
  - Live host edits: `update_live_meeting(title?, intent?, topic?, cloud_enabled?)`, `manage_meeting_card_item(action="add|update|remove|pin|unpin|confirm", ...)`, `manage_meeting_question(action="ask|answer|dismiss|reopen", ...)`, `update_meeting_transcript_or_speaker(action="rename_participant|reassign_speaker", ...)`, `undo_live_meeting_action(event_seq)`
  - AI requests: `request_meeting_note_adjustment(text, wait=true, timeout_s=60)`, `request_meeting_custom_report(request_text, meeting_id?)`
- **Act as Meeting Intelligence** (`meeting_intelligence`, off by default; all accept optional `device_id` for online paired clients when enabled on both host and client):
  - `patch_meeting_state`, `report_meeting_agent_activity`, `complete_meeting_note_adjustment`, `complete_meeting_finalization`, `submit_meeting_custom_report` (see `references/meeting-intelligence.md`)

## 8. Models, Microphones, Files, Remote Host & Window Control

- **Live read** (no write switch): `get_engine_status`, `list_models`, `list_audio_devices`, `get_remote_status`
- **Control app** (`control_app`):
  - Models & devices: `select_model(engine, model?)`, `download_model(model_name)`, `select_audio_device(name, hostapi?)`
  - Files & remote host: `transcribe_audio_file(path, language?)`, `reconnect_remote()`
  - Desktop UI & Scratchpad: `control_window(action, text?, tab?)` where `action` is `show`, `minimize_to_tray`, `open_scratchpad`, `show_in_scratchpad` (loads up to 20,000 chars into Scratchpad), `set_compact_mode`, `set_normal_mode`, or `switch_tab` (`quick_record`, `upload`, `walkthrough`, `meeting`)

## 9. Live Events & Push Webhooks (MCP Events)

- **Follow live events** (`live_events`, on by default): poll `recent_events(types?, since_seq?, limit=20)`. Returns `events`, `last_seq`, `has_more`, and `gap` (`true` if older events were evicted).
- **MCP Events webhooks** (when `capabilities.mcp_events` is `true` and `live_events` is on): JSON-RPC `events/list`, `events/subscribe`, `events/unsubscribe` deliver signed Standard Webhooks POSTs for any public event type (with optional `action_id` / `modes` filters on recording/transcription/action/channel/route events).

### Public Event Types
- **Dictation & Actions**: `recording.started`, `recording.stopped`, `recording.canceled`, `transcription.preview`, `transcription.completed`, `transcription.failed`, `history.saved`, `action.ran`, `channel.message`, `route.decided`, `filter.failed`
- **Meetings**: `meeting.started`, `meeting.paused`, `meeting.resumed`, `meeting.ended`, `meeting.finalized`, `meeting.segments`, `meeting.voice_command`, `meeting.human_guidance`, `meeting.note_adjustment_requested`, `meeting.redecoded`, `meeting.finalization_ready`, `meeting.custom_report_requested` *(Note: Jev `live_highlights`, `citation_check`, and radar updates have no separate push event — read them via `get_meeting_intelligence_context` or `get_meeting_dashboard_state`.)*
- **Walkthroughs**: `walkthrough.started`, `walkthrough.shot_added`, `walkthrough.finished`, `walkthrough.writeup_completed`
