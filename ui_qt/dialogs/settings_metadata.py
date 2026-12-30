"""Lightweight destinations and search copy, independent of widget creation.

Control routes are explicit so existing deep links can request a control and
build its owning page. Search metadata mirrors the page's tile/field copy.
"""
import sys

ORIGINAL_WINDOW_DESCRIPTION = (
    "Switches back to the window where recording started. Keep the intended "
    "tab and field selected. If the window is unavailable or the browser "
    "title changes, copy the text from History."
)

CONTROL_DESTINATIONS = {'mcp_page': 'mcp',
 'mcp_view': 'mcp',
 'mcp_history_tile': 'mcp',
 'backup_page': 'backup',
 'backup_create_tile': 'backup',
 'backup_restore_tile': 'backup',
 'backup_schedule_tile': 'backup',
 'storage_page': 'storage',
 'storage_main_tile': 'storage',
 'storage_folders_tile': 'storage',
 'storage_host_link_tile': 'storage',
 'host_mode_page': 'host_mode',
 'host_overview_tile': 'host_mode',
 'host_storage_tile': 'host_mode',
 'host_folders_tile': 'host_mode',
 'host_clients_tile': 'host_mode',
 'hf_policy_combo': 'downloads',
 'auto_paste_tile': 'general',
 'auto_paste_check': 'general',
 'restore_clipboard_tile': 'general',
 'restore_clipboard_check': 'general',
 'copy_clipboard_tile': 'general',
 'copy_clipboard_check': 'general',
 'minimize_tray_tile': 'general',
 'minimize_tray_check': 'general',
 'update_check_tile': 'general',
 'update_check_check': 'general',
 'update_notify_tile': 'general',
 'update_notify_check': 'general',
 'update_restart_prompt_tile': 'general',
 'update_restart_prompt_check': 'general',
 'update_beta_tile': 'general',
 'update_beta_check': 'general',
 'ui_theme_combo': 'appearance',
 'ui_theme_tile': 'appearance',
 'ui_font_scale_combo': 'appearance',
 'ui_font_scale_tile': 'appearance',
 'transcription_progress_tile': 'appearance',
 'transcription_progress_check': 'appearance',
 'streaming_layout_tile': 'appearance',
 'streaming_layout_bar': 'appearance',
 'streaming_font_size_tile': 'appearance',
 'streaming_font_size_spinbox': 'appearance',
 'recording_look_bar': 'appearance',
 'recording_look_tile': 'appearance',
 'recording_look_preview': 'appearance',
 'recording_parts': 'appearance',
 'recording_dot_switch': 'appearance',
 'recording_text_switch': 'appearance',
 'recording_clock_switch': 'appearance',
 'accessibility_status': 'general',
 'accessibility_setup_button': 'general',
 '_accessibility_timer': 'general',
 'audio_device_combo': 'recording',
 'audio_device_tile': 'recording',
 'microphone_backup_tile': 'recording',
 'audio_echo_cancellation_tile': 'recording',
 'audio_echo_cancellation_check': 'recording',
 'recording_sounds_tile': 'recording',
 'recording_sounds_check': 'recording',
 'recording_retention_combo': 'recording',
 'recording_retention_tile': 'recording',
 'max_recordings_label': 'recording',
 'max_recordings_spinbox': 'recording',
 'max_recordings_mb_label': 'recording',
 'max_recordings_mb_spinbox': 'recording',
 'recordings_usage_label': 'recording',
 'streaming_enabled_tile': 'recording',
 'streaming_enabled_check': 'recording',
 'transcript_cleanup_tile': 'cleanup',
 'transcript_cleanup_check': 'cleanup',
 'cleanup_level_tile': 'cleanup',
 'cleanup_level_bar': 'cleanup',
 'cleanup_level_note': 'cleanup',
 'cleanup_model_tile': 'cleanup',
 'cleanup_prompt_edit': 'cleanup',
 'cleanup_prompt_tile': 'cleanup',
 'cleanup_prompt_edit_btn': 'cleanup',
 'cleanup_prompt_reset_btn': 'cleanup',
 'cleanup_profiles_panel': 'cleanup_profiles',
 'cleanup_rules_gate_tile': 'cleanup_rules',
 'cleanup_rules_turn_on_btn': 'cleanup_rules',
 'cleanup_rules_composer_tile': 'cleanup_rules',
 'cleanup_rule_input': 'cleanup_rules',
 'cleanup_rule_mic_btn': 'cleanup_rules',
 'cleanup_rule_add_btn': 'cleanup_rules',
 'cleanup_rule_activity': 'cleanup_rules',
 'cleanup_rule_status': 'cleanup_rules',
 'cleanup_rules_library_tile': 'cleanup_rules',
 'cleanup_rules_count': 'cleanup_rules',
 'cleanup_rules_list': 'cleanup_rules',
 'cleanup_rules_empty': 'cleanup_rules',
 'cleanup_rule_edit_btn': 'cleanup_rules',
 'cleanup_rule_delete_btn': 'cleanup_rules',
 'meeting_model_tile': 'meeting_intelligence',
 'meeting_agent_picker': 'meeting_intelligence',
 'meeting_past_recall_tile': 'meeting_intelligence',
 'meeting_past_recall_check': 'meeting_intelligence',
 'meeting_context_folder_tile': 'meeting_intelligence',
 'meeting_context_folder_check': 'meeting_intelligence',
 'meeting_context_folder_path': 'meeting_intelligence',
 'typesafe_key_notice': 'meeting_fast',
 'open_typesafe_key_btn': 'meeting_fast',
 'typesafe_enabled_tile': 'meeting_fast',
 'typesafe_enabled_check': 'meeting_fast',
 'typesafe_topic_shift_tile': 'meeting_fast',
 'typesafe_topic_shift_check': 'meeting_fast',
 'typesafe_voice_commands_tile': 'meeting_fast',
 'typesafe_voice_commands_check': 'meeting_fast',
 'typesafe_feature_tiles': 'meeting_fast',
 'typesafe_switch_route_btn': 'meeting_fast',
 'typesafe_route_tile': 'meeting_fast',
 'typesafe_route_bar': 'meeting_fast',
 'typesafe_text_model_bar': 'meeting_fast',
 'typesafe_route_test_btn': 'meeting_fast',
 'typesafe_route_status': 'meeting_fast',
 'typesafe_destination_label': 'meeting_fast',
 'meeting_end_redecode_tile': 'meeting_after',
 'meeting_end_redecode_check': 'meeting_after',
 'meeting_end_polish_tile': 'meeting_after',
 'meeting_end_polish_check': 'meeting_after',
 'meeting_end_report_tile': 'meeting_after',
 'meeting_end_report_check': 'meeting_after',
 'meeting_review_tile': 'meeting_after',
 'meeting_review_check': 'meeting_after',
 'meeting_review_sensitivity': 'meeting_after',
 'meeting_report_ribbon_tile': 'meeting_after',
 'meeting_report_brief_tile': 'meeting_after',
 'meeting_report_signal_tile': 'meeting_after',
 'meeting_report_ribbon_check': 'meeting_after',
 'meeting_report_brief_check': 'meeting_after',
 'meeting_report_signal_check': 'meeting_after',
 'meeting_report_views_title': 'meeting_after',
 'meeting_report_views_info': 'meeting_after',
 'meeting_report_views_hint': 'meeting_after',
 'meeting_confirm_delete_tile': 'meeting_after',
 'meeting_confirm_delete_check': 'meeting_after',
 'meeting_web_ui_check': 'meeting_dashboard',
 'meeting_web_ui_tile': 'meeting_dashboard',
 'meeting_bind_combo': 'meeting_dashboard',
 'meeting_bind_tile': 'meeting_dashboard',
 'meeting_bind_warning': 'meeting_dashboard',
 'meeting_port_spinbox': 'meeting_dashboard',
 'meeting_port_tile': 'meeting_dashboard',
 'meeting_call_policy_tile': 'meeting_calls',
 'meeting_call_policy_combo': 'meeting_calls',
 'meeting_call_auto_stop_tile': 'meeting_calls',
 'meeting_call_auto_stop_check': 'meeting_calls',
 'meeting_check_in_tile': 'meeting_calls',
 'meeting_check_in_combo': 'meeting_calls',
 'meeting_call_apps_container': 'meeting_calls',
 'api_key_combo': 'api_keys',
 'api_key_credential_tile': 'api_keys',
 'api_key_status_icon': 'api_keys',
 'api_key_status': 'api_keys',
 'api_key_uses_caption': 'api_keys',
 'api_key_entry_tile': 'api_keys',
 'api_key_store_caption': 'api_keys',
 'api_key_edit': 'api_keys',
 'api_key_show_button': 'api_keys',
 'api_key_save_button': 'api_keys',
 'api_key_test_button': 'api_keys',
 'api_key_remove_button': 'api_keys',
 'hotkeys_enabled_tile': 'hotkeys',
 'hotkeys_enabled_check': 'hotkeys',
 'hotkeys_disabled_banner': 'hotkeys',
 'hotkeys_sections': 'hotkeys',
 '_hotkey_instruction': 'hotkeys',
 '_hotkey_instruction_text': 'hotkeys',
 'record_mode_combo': 'hotkeys',
 'meeting_redecode_coverage_guard_tile': 'advanced',
 'meeting_redecode_coverage_guard_check': 'advanced',
 'developer_mode_tile': 'advanced',
 'developer_mode_check': 'advanced'}

MODEL_CONTROL_DESTINATIONS = {'engine_combo': 'voice_model',
 'engine_caption': 'voice_model',
 'ondemand_whisper_picker': 'voice_model',
 'ondemand_whisper_field': 'voice_model',
 'speech_controls': 'voice_model',
 'api_server': 'voice_model',
 'engine_inventory_title': 'voice_model',
 'engine_inventory_row': 'voice_model',
 'engine_inventory_label': 'voice_model',
 'speech_download_button': 'voice_model',
 'text_model_picker': 'cleanup',
 'cleanup_reasoning_combo': 'cleanup',
 'cleanup_model_tile': 'cleanup',
 'meeting_engine_combo': 'meeting_voice',
 'meeting_source_combo': 'meeting_voice',
 'meeting_source_field': 'meeting_voice',
 'meeting_whisper_picker': 'meeting_voice',
 'meeting_local_model_field': 'meeting_voice',
 'meeting_remote_controls': 'meeting_voice',
 'meeting_remote_test': 'meeting_voice',
 'meeting_remote_status': 'meeting_voice',
 'meeting_runtime_label': 'meeting_voice',
 'meeting_language_combo': 'meeting_voice',
 'meeting_speaker_id_combo': 'meeting_voice',
 '_speaker_id_backend_previous': 'meeting_voice',
 'speaker_id_status': 'meeting_voice',
 'meeting_agent_picker': 'meeting_intelligence',
 'meeting_live_thinking_combo': 'meeting_intelligence',
 'meeting_final_thinking_combo': 'meeting_intelligence',
 'meeting_model_picker': 'meeting_intelligence',
 'meeting_agent_core_combo': 'meeting_intelligence',
 'meeting_backup_agent_combo': 'meeting_intelligence',
 'meeting_model_tile': 'meeting_intelligence'}

PAGE_SEARCH_FIELDS = {'mcp': [('mcp_view',
                              'Local API & MCP server',
                              'Expose history, meetings, live events, actions, recording control, '
                              'text filters, MCP Events, Tailscale access, and Claude Code channel '
                              'to local tools and AI assistants.'),
                             ('mcp_history_tile',
                              "Share this computer's history through the paired host's MCP",
                              'Allow assistants to search saved dictations and meetings and read '
                              'transcripts and insights on this computer while OpenWhisper is running.')],
 'general': [('auto_paste_tile', 'Paste into the active window', ''),
             ('restore_clipboard_tile',
              'Restore the clipboard after pasting',
              'Puts back what you had copied once a paste lands, including Command Mode '
              'rewrites. Turn off to keep the pasted text on the clipboard.'),
             ('copy_clipboard_tile',
              'Copy to the clipboard',
              'Keeps the transcript on the clipboard when auto-paste is off or unavailable.'),
             ('minimize_tray_tile',
              'Minimize to the system tray on close',
              'Closing the window keeps OpenWhisper running in the tray, so hotkeys and recording '
              'stay available.'),
             ('update_check_tile',
              'Check for updates automatically',
              'When OpenWhisper starts and every 4 hours while it runs, asks GitHub '
              '(api.github.com) for the latest release. The request includes the app version, no '
              'account or device ID. Nothing is installed without your approval.'),
             ('update_notify_tile',
              'Notify me about updates',
              'Shows an Update button in the title bar and the tray menu when a newer release is '
              'found. Requires automatic checks.'),
             ('update_restart_prompt_tile',
              'Ask me to restart after an update',
              'When OpenWhisper is updated while it is running, offers to restart so the update '
              'finishes. Turn off if you chose "Don\'t show this again" and changed your mind.'),
             ('update_beta_tile',
              'Get beta updates',
              'Also offers test releases a few days before everyone else gets them. They are '
              'verified like any release but may have rough edges. Turning this off never '
              'downgrades: you keep the beta until a newer regular release is out.')],
 'appearance': [('ui_theme_tile', 'Theme', 'Dark, light, or match your operating system.'),
                ('ui_font_scale_tile',
                 'Font size',
                 'Text size in windows and dialogs. The live preview has its own size below.'),
                ('recording_look_tile',
                 'Recording overlay',
                 'How the overlay near your pointer looks while you speak. Every look but '
                 'Classic moves with your voice; Classic is the original particles.'),
                ('transcription_progress_tile',
                 'Transcription progress',
                 'Shows a percentage and a bar while a recording or file is worked through, '
                 'when the engine reports how far it is. Turn off to show only the '
                 'animation.'),
                ('streaming_layout_tile',
                 'Live preview layout',
                 'Where the look goes once your words appear: shrunk into a header above them, '
                 'or full size under them.'),
                ('streaming_font_size_tile',
                 'Live preview text size',
                 'The words that appear near your pointer as you speak, when Real-time '
                 'transcription preview is on under Recording.')],
 'recording': [('audio_device_tile',
                'Preferred microphone',
                'Used for dictation and meetings.'),
               ('microphone_backup_tile',
                "If it's unplugged, use",
                'OpenWhisper moves down this list, even in the middle of a dictation.'),
               ('streaming_enabled_tile',
                'Real-time transcription preview',
                'Shows text as you speak on the near-cursor overlay. Nemotron uses native '
                'streaming; Parakeet transcribes short audio chunks with the loaded model; Local '
                'Whisper uses a separate tiny.en preview model. The final transcript uses your '
                'selected model and follows the General paste and clipboard settings. Its text '
                'size is under Appearance.'),
               ('audio_echo_cancellation_tile',
                'Cancel system audio',
                'Off by default. Captures system audio alongside your microphone during dictation '
                'and uses WebRTC echo cancellation to strip out speakers (shows, videos, music) '
                'before transcription. Skips automatically when no speaker bleed is detected, '
                'such as with headphones. On macOS, requires System Audio Recording permission.'),
               ('recording_sounds_tile',
                'Recording sounds',
                'Play a sound when you start, stop, or cancel a recording. Silent during meetings.'),
               ('recording_retention_tile',
                'Keep recordings',
                'Limit saved audio by count or folder size. Failed recordings use space first '
                'until retried or discarded. The oldest other files expire automatically. History '
                'keeps the text even when there’s no room for new audio.')],
 'cleanup': [('transcript_cleanup_tile',
              'Clean up transcripts with AI',
              'Runs the selected language model on each dictated transcript after transcription, '
              "together with your learned rules. The provider's key lives under API keys."),
             ('cleanup_level_tile',
              'Cleanup level',
              'How much the AI changes your words. Every level keeps the language you spoke and '
              "never adds anything you didn't say."),
             ('cleanup_prompt_tile',
              'Custom prompt (optional)',
              "Replaces the level's instructions with your own. Learned rules still apply. While "
              "it's empty, the box previews the level's instructions."),
             ('cleanup_model_tile',
              'Cleanup model',
              'The provider and model that rewrite each dictation. Cleanup profiles use it too. '
              "The provider's key lives under API keys."),
             ('cleanup_reasoning_combo', 'Thinking level', '')],
 'cleanup_rules': [('cleanup_rules_gate_tile',
                    'AI cleanup is off',
                    'Learned rules only apply when AI cleanup runs, so teaching and editing them '
                    "waits until it's on."),
                   ('cleanup_rules_composer_tile',
                    'Teach a new rule',
                    'Type or dictate an instruction in your own words. Your AI cleanup model '
                    "rewrites it as a clear rule, and you review it before it's saved."),
                   ('cleanup_rules_library_tile',
                    'Your rules',
                    'Select a rule or double-click it to edit. Every rule applies to AI cleanup, '
                    'and to profiles set to also apply learned rules.')],
 'meeting_intelligence': [('meeting_past_recall_tile',
                           'Search past transcripts',
                           'Off by default. The agent can look up names and prior decisions from '
                           'stored meetings. Excerpts leave this machine the same way the current '
                           'transcript does.'),
                          ('meeting_context_folder_tile',
                           'Search a knowledge folder',
                           'Choose a local folder, for example an Obsidian vault. Matched excerpts '
                           'leave this machine the same way the current transcript does. Images, '
                           'audio, and video are not read.'),
                          ('meeting_model_tile',
                           'Insights model',
                           "Pi or OpenCode SDK runs live cards, the note taker, polish, "
                           'summaries, and the final report with this endpoint and your API key.'),
                          ('meeting_agent_core_combo', 'Agent core', ''),
                          ('meeting_live_thinking_combo', 'Thinking during the meeting', ''),
                          ('meeting_final_thinking_combo', 'Thinking for the final report', ''),
                          ('meeting_backup_agent_combo',
                           'Backup agent',
                           'If AI insights stop working during a meeting, this agent takes over '
                           'and receives the transcript through its own sign-in.')],
 'remote_engine': [
     ('find_tile', 'Find a computer', 'Discover hosts, enter an address or pair with a code'),
     ('client_tile', 'Paired host', 'Connect to another computer and use its remote engine. Rename, forget or manage models'),
     ('capabilities_tile', 'Which computer does each job', 'Host capabilities. Use for dictation, meetings, AI cleanup, fast judgments, walkthrough write-ups and meeting AI on the paired host'),
     ('storage_tile', 'Where records are kept', 'History, recordings and meetings on this computer or host'),
     ('share_tile', "Share this computer's engine", 'Host, listen and accept pair requests'),
     ('management_tile', 'Manage models from paired computers', 'Allow paired computers to manage models. Remote model downloads'),
     ('keep_records_tile', 'Keep records for paired computers', 'Remote history and recordings'),
     ('manage_mcp_tile', 'Manage MCP from paired computers', 'Allow paired computers to manage MCP. Remote MCP server'),
     ('invite_tile', 'Client invite link & QR code', 'Invite another computer on your network to install and pair'),
     ('invite_cache_tile', 'Cache installers for LAN invites', 'Keep downloaded installers locally for faster client setup'),
     ('tailscale_tile', 'Pair my Tailscale computers without a code', 'Tailnet pairing'),
     ('port_tile', 'Port', 'Clients connect to this port'),
     ('devices_tile', 'Paired computers', 'Pair, manage or remove computers'),
 ],
 'meeting_fast': [('typesafe_feature_tiles.citations', 'Advisory citation checks', 'Flag weak evidence'),
                  ('typesafe_feature_tiles.semantic_search', 'Semantic history search', 'Rank past excerpts by meaning'),
                  ('typesafe_feature_tiles.question_radar', 'Open questions radar', 'Find unanswered questions'),
                  ('typesafe_feature_tiles.highlights', 'Live highlight pulses', 'Mark decisions and takeaways'),
                  ('typesafe_key_notice', 'No TypeSafe API key', ''),
                  ('typesafe_route_tile',
                   'Judge',
                   'Run fast judgments on Jev with a TypeSafe key or through OpenRouter, on '
                   'OpenAI Decisions (gpt-6-luna), or on your own text model (the AI insights '
                   'or AI cleanup one), which can run on this computer with Ollama, LM Studio, '
                   'vLLM, llama.cpp or LocalAI. Test sends one tiny judgment.'),
                  ('typesafe_enabled_tile',
                   'Live checks',
                   'Experimental, off by default. Answers narrow yes/no questions about a minute of transcript '
                   'fast with Jev or OpenAI Decisions, seconds with a text model; never writes text.'),
                  ('typesafe_topic_shift_tile',
                   'Semantic topic changes',
                   'Fire early checkpoints on a judged topic change instead of word overlap. '
                   'Doubled precision on human-labelled meetings; falls back to word overlap when '
                   'no answer arrives.'),
                  ('typesafe_voice_commands_tile',
                   'Spoken instructions',
                   '"Note taker, mark that as a decision", "…add an action item", "…put that in '
                   'the notes", "…new topic: budget". Only segments naming the assistant are '
                   'judged. Recap updates notes; "replace X with Y" applies a reversible '
                   'transcript correction.')],
 'meeting_after': [('meeting_end_redecode_tile',
                    'Re-transcribe the full recording',
                    'After a meeting ends, recut the continuous session audio on longer quiet gaps and '
                    're-transcribe with your meeting speech engine. Live capture is unchanged.'),
                   ('meeting_end_polish_tile',
                    'Clean up the transcript with the LLM',
                    'Rewrites the finished transcript for readability. Needs AI insights on for '
                    'the meeting.'),
                   ('meeting_end_report_tile',
                    'Write the final report',
                    'Topic, summary, and cards, generated once live captions finish. Needs AI '
                    'insights on for the meeting.'),
                   ('meeting_review_tile',
                    'Review uncertain insights at the end',
                    'Optional, for new meetings. Gives the Fast judgments judge relevant transcript '
                    'excerpts, speaker names, and insights to identify ambiguities. Start with the '
                    'three highest-priority questions, then choose Review more to see the rest. No '
                    'audio is sent. Requires AI insights and Fast judgments on the Fast judgments '
                    'page.'),
                   ('meeting_report_ribbon_tile',
                    'Ribbon',
                    'Timeline walk. Adds timeline beats and polished minutes, which is the main '
                    'token cost.'),
                   ('meeting_report_brief_tile',
                    'Brief',
                    'One-page editorial summary. Reuses the same cards as Signal.'),
                   ('meeting_report_signal_tile',
                    'Signal',
                    'One-screen glance. Reuses the same cards as Brief.'),
                   ('meeting_confirm_delete_tile',
                    'Ask before deleting a meeting',
                    'Confirm before removing a past meeting and ask whether to also delete its '
                    'saved audio recordings.')],
 'meeting_calls': [('meeting_call_policy_tile',
                    'Call detection',
                    'Watch for active calls in Zoom, Teams, Meet, Discord, Slack, and browsers, '
                    'and offer to start or auto-start Meeting Mode.'),
                   ('meeting_call_auto_stop_tile',
                    'End meeting when the call ends',
                    'Automatically stop recording after a short countdown when the call window closes.'),
                   ('meeting_check_in_tile',
                    'Meeting check-in',
                    'Get a reminder to keep recording or end the meeting. '
                    'Pauses don’t count. Recording continues if you don’t respond.'),
                   ('meeting_call_apps_container',
                    'Per-app call rules',
                    'Choose Ask, Always record, or Ignore for each call app and website.')],
 'meeting_dashboard': [('meeting_web_ui_tile',
                        'Share meetings in browser',
                        'Start a browser dashboard and guest link when a meeting begins so '
                        'others can follow without installing OpenWhisper. Keep off for private '
                        'in-app meetings.'),
                       ('meeting_bind_tile',
                        'Who can open the dashboard',
                        'Localhost keeps the live dashboard on this computer. Sharing serves it to '
                        'other devices on your local network.'),
                       ('meeting_port_tile',
                        'Dashboard port',
                        'Automatic lets the meeting server pick a free port each session. Pick a '
                        'fixed port only if you need a stable link.')],
 'api_keys': [('api_key_credential_tile',
               'Credential',
               'Choose the provider whose key you want to save or test.'),
              ('api_key_entry_tile', 'Add or replace a key', '')],
 'hotkeys': [('hotkeys_enabled_tile',
              'Enable global hotkeys',
              'Listen for shortcuts while using other apps. Turn off to stop OpenWhisper from '
              'installing a keyboard hook; you can still record from the main window or tray.')],
 'advanced': [('meeting_redecode_coverage_guard_tile',
               'Keep the live transcript if re-transcription is much shorter',
               "Reject a re-transcription with fewer than 80% of the live transcript's words. Word "
               'count does not measure accuracy. Applies after a meeting ends and when retrying saved '
               'meetings. Off by default.'),
              ('developer_mode_tile',
               'Developer mode',
               'Unlocks a Demo link on the Meeting Mode tab. The demo opens the '
               'dashboard with a fake transcript so you can test end-of-meeting cleanup and the '
               'final report without recording a real meeting.')],
 'walkthroughs': [('walkthrough_capture_mode_tile',
                   'Walkthrough capture mode',
                   'Choose Guided or Instant screenshot capture, countdown delay, export format, '
                   'and AI write-up model and styles for Walkthroughs.')],
 'cleanup_profiles': [('cleanup_profiles_panel',
                       'Cleanup profiles',
                       'Named AI cleanup prompt templates with their own tile, colour, icon and '
                       'hotkey, automatic per-app or website matching, and a place to try them.')],
 'voice_model': [('ondemand_whisper_picker', 'Model', ''),
                 ('api_server',
                  'API server and model',
                  'Send audio to OpenAI (including Astra), Groq, Google Gemini, AssemblyAI, Cohere, Speaches, '
                  'LocalAI, vLLM, whisper.cpp or a custom OpenAI-compatible server.'),
                 ('engine_combo', 'Recording engine', '')],
 'meeting_voice': [('meeting_whisper_picker', 'Meeting speech model', ''),
                   ('meeting_engine_combo', 'Speech engine',
                    'Meetings use the dictation engine, or one of their own.'),
                   ('meeting_source_combo', 'Runs on', ''),
                   ('meeting_language_combo', 'Spoken language', ''),
                   ('meeting_quick_record_combo', 'Quick Record during meetings',
                    'Keep dictation private or share microphone audio with the meeting.'),
                   ('meeting_speaker_id_combo', 'Speaker identification', '')],
 'downloads': [('engine_device_combo',
                'Device',
                'Choose Auto, GPU, or CPU per speech engine. Dictation and Meeting Mode inherit these.'),
               ('engine_compute_combo',
                'Quantization',
                'Precision for Local Whisper (auto, float16, int8_float16, int8, float32). Shared by Dictation and Meeting Mode.')],
 'host_mode': [('host_overview_tile',
                'Host overview',
                'Live sharing status, network addresses, active capabilities, paired clients, '
                'remote engine host telemetry, and privacy options to hide device names in shared stats.'),
               ('host_storage_tile',
                'Disk fullness & storage limits',
                'Disk fullness bar, client storage limit quota, per-client storage limit, '
                'keep records for paired computers, and low disk space reserve.'),
               ('host_folders_tile',
                'Folders stored on this host',
                'Main client save folder, client folders for dictation audio, meeting spools, '
                'walkthrough captures, staging cache, temporary uploads, LAN installer cache, and SQLite database.'),
               ('host_clients_tile',
                'Paired clients & per-client storage',
                'Paired clients, connected status, individual client save location, per-client usage, '
                'orphaned records recovery, and delete unpaired client records.')],
 'storage': [('storage_main_tile',
              'Main save folder',
              'Choose where OpenWhisper saves local dictation recordings, meeting recordings, '
              'and walkthroughs or screenshots.'),
             ('storage_folders_tile',
              'Individual folders',
              'Change the save directory for dictation recordings, meeting recordings, or '
              'walkthroughs and screenshots separately.'),
             ('storage_host_link_tile',
              'Host Mode storage',
              'Open Host Mode storage settings for paired computers.')],
 'backup': [('backup_create_tile', 'Back up local data',
             'Save local settings, transcription history, meeting data, and optionally recordings.'),
            ('backup_restore_tile', 'Inspect and restore',
             'Review a backup archive before staging a restore and restart.'),
            ('backup_schedule_tile', 'Schedule',
             'Automatic local backups: off, daily, or weekly; set destination and retention count.')]}

PAGE_HELP_TEXT = {'voice_model': ['For dictation previews, Nemotron uses native streaming; Parakeet transcribes '
                 'short audio chunks with the loaded model; Local Whisper uses a separate tiny.en '
                 'model. The final transcript uses your selected model. Nemotron and Moonshine '
                 'provide native live previews in Meeting Mode.'],
 'host_mode': ['Paired computers store dictation audio, meeting spools, and walkthroughs in '
               'isolated device folders on this host, with optional total and per-client GB quotas.']}


def merge_page_module(key: str, module) -> None:
    """Route a page module's controls and search copy like a built-in page's.

    Settings hands each page module over when it imports it, so this file
    never imports page code itself.
    """
    for name in getattr(module, "CONTROL_ATTRS", ()):
        CONTROL_DESTINATIONS[name] = key
    PAGE_SEARCH_FIELDS[key] = list(getattr(module, "SEARCH_FIELDS", ()))

if sys.platform == "win32":
    CONTROL_DESTINATIONS["original_window_tile"] = "general"
    CONTROL_DESTINATIONS["original_window_check"] = "general"
    PAGE_SEARCH_FIELDS["general"].insert(3, (
        "original_window_tile", "Paste into original window", ORIGINAL_WINDOW_DESCRIPTION,
    ))
