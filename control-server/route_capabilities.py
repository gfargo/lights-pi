"""What each route lets its caller do: one capability per route and method.

Pure: no Flask, no files. Nothing is refused because of a tag. This is the
classification that a check of who may do what reads, kept in one table so
``app.py`` needs no edit per route.

A capability says what a request does to the show, not who may send it:

    view          read the show, the rig and its health
    show.run      run a show that exists: GO, stop, blackout, grand master
    show.check    check the rig before a show, and rehearsal notes
    look.recall   put a saved or named look on the rig, live
    show.edit     change what is stored, or write raw levels
    ai.build      ask an AI to do any of this, and the chat history
    device.admin  the machine, its workspace, its settings and its logs

``capability(endpoint, method)`` is the route's own tag. ``required(...)``
also looks at the body of the routes that carry actions (``/api/action``,
``/api/batch``) and returns every capability the request needs.

Anything not listed here is ``device.admin``: a route nobody classified is
treated as the most sensitive kind, so forgetting one can't open it up.
``tests/test_route_capabilities.py`` fails when a core route has no tag, or
a tag names a route that is gone.

Extension routes (``/api/ext/<name>/...``) and pages are not listed, so they
are ``device.admin`` for every method, reads included. The core can't know what
an extension's route does, and a GET may return an account or a key. An
extension needs a way to say otherwise before any check uses these tags.

Reads are ``view`` with these exceptions: logs and settings pages
(``device.admin``), what Chat holds (``ai.build``), and downloads of a whole
workspace or snapshot (``show.edit``). Signing in and out, the static files
and ``/healthz`` are ``view`` here; which of them answer without a session
is ``_is_auth_exempt`` in app.py, a separate question.
"""
from __future__ import annotations

VIEW = "view"
SHOW_RUN = "show.run"
SHOW_CHECK = "show.check"
LOOK_RECALL = "look.recall"
SHOW_EDIT = "show.edit"
AI_BUILD = "ai.build"
DEVICE_ADMIN = "device.admin"

CAPABILITIES = (VIEW, SHOW_RUN, SHOW_CHECK, LOOK_RECALL, SHOW_EDIT, AI_BUILD, DEVICE_ADMIN)
UNKNOWN = DEVICE_ADMIN

# (method, endpoint) -> capability. The endpoint is the Flask endpoint name
# (the view function's, for a core route). HEAD follows GET.
ROUTES: dict[tuple[str, str], str] = {
    # Pages, static files, signing in
    ("GET", "static"): VIEW,
    ("GET", "vendor_static"): VIEW,
    ("GET", "static_js_file"): VIEW,
    ("GET", "index"): VIEW,
    ("GET", "show_mode"): VIEW,
    ("GET", "login"): VIEW,
    ("POST", "login"): VIEW,
    ("GET", "logout"): VIEW,
    ("POST", "logout"): VIEW,
    ("GET", "auth_check"): VIEW,
    ("GET", "pwa_manifest"): VIEW,
    ("GET", "pwa_service_worker"): VIEW,
    ("GET", "pwa_icon"): VIEW,
    ("GET", "show_icon"): VIEW,
    ("GET", "serve_theme_css"): VIEW,
    ("GET", "serve_logo"): VIEW,
    ("GET", "get_brand"): VIEW,
    ("GET", "healthz"): VIEW,
    ("GET", "get_status"): VIEW,
    ("GET", "sse_events"): VIEW,
    ("GET", "debug_dmx_state"): VIEW,             # only with MOCK_DMX=1

    # Running a show
    ("POST", "blackout"): SHOW_RUN,
    ("GET", "get_grand_master"): VIEW,
    ("POST", "set_grand_master"): SHOW_RUN,
    ("POST", "apply_even_grand_master"): DEVICE_ADMIN,      # restarts QLC+
    ("GET", "show_running"): VIEW,
    ("GET", "show_resume_status"): VIEW,
    ("POST", "show_resume"): SHOW_RUN,
    ("GET", "get_show_settings"): VIEW,
    ("POST", "set_show_settings"): SHOW_EDIT,
    ("GET", "list_active_cue_lists"): VIEW,
    ("POST", "go_cue_list"): SHOW_RUN,
    ("POST", "stop_cue_list"): SHOW_RUN,
    ("POST", "pause_cue_list"): SHOW_RUN,
    ("POST", "resume_cue_list"): SHOW_RUN,
    ("POST", "seek_cue_list"): SHOW_RUN,
    ("POST", "cue_list_time_route"): SHOW_RUN,
    ("GET", "cue_stack_active"): VIEW,
    ("POST", "cue_stack_go"): SHOW_RUN,
    ("POST", "cue_stack_back"): SHOW_RUN,
    ("POST", "cue_stack_release"): SHOW_RUN,
    # Show mode's Reconnect: restarts QLC+, and only when it has lost the
    # DMX adapter (409 otherwise), so the booth can save its own show.
    ("POST", "reconnect_output"): SHOW_RUN,

    # Checking the rig
    ("GET", "preshow_check"): SHOW_CHECK,
    ("POST", "preshow_walk"): SHOW_CHECK,
    ("POST", "identify_fixture"): SHOW_CHECK,
    ("POST", "diagnostics_dmx_readback"): SHOW_CHECK,       # writes an unused channel
    ("POST", "diagnostics_rf_scan"): SHOW_CHECK,
    ("GET", "list_rehearsal_marks"): VIEW,
    ("POST", "add_rehearsal_mark"): SHOW_CHECK,
    ("PATCH", "update_rehearsal_mark"): SHOW_CHECK,
    ("DELETE", "delete_rehearsal_mark"): SHOW_CHECK,
    ("DELETE", "clear_resolved_rehearsal_marks"): SHOW_CHECK,

    # Live looks
    ("POST", "handle_action"): LOOK_RECALL,                 # by its action: see ACTIONS
    ("POST", "batch_action"): LOOK_RECALL,                  # by each step's action
    ("POST", "activate_scene"): LOOK_RECALL,
    ("POST", "apply_group_template"): LOOK_RECALL,
    ("POST", "apply_palette"): LOOK_RECALL,
    ("POST", "start_chase"): LOOK_RECALL,
    ("POST", "stop_chase"): LOOK_RECALL,
    ("POST", "start_effect"): LOOK_RECALL,
    ("POST", "stop_effect"): LOOK_RECALL,
    ("POST", "stop_all_effects"): LOOK_RECALL,
    ("GET", "effects_speed"): VIEW,
    ("POST", "effects_speed"): LOOK_RECALL,
    ("POST", "tap_effect_tempo"): LOOK_RECALL,
    ("GET", "effects_tempo"): VIEW,
    ("POST", "effects_tempo"): LOOK_RECALL,
    ("GET", "tempo_sources_route"): VIEW,
    ("POST", "tempo_sources_route"): SHOW_EDIT,             # a saved setting: what sets the tempo
    ("GET", "flash_holds"): VIEW,
    ("POST", "flash_press"): LOOK_RECALL,
    ("POST", "flash_release"): LOOK_RECALL,
    ("POST", "flash_release_some"): LOOK_RECALL,
    ("GET", "get_audio_state"): VIEW,
    ("POST", "enable_audio"): LOOK_RECALL,
    ("POST", "disable_audio"): LOOK_RECALL,
    ("POST", "set_audio_sensitivity"): LOOK_RECALL,
    ("POST", "set_audio_beat_offset"): LOOK_RECALL,
    ("POST", "set_audio_beat"): LOOK_RECALL,
    ("POST", "calibrate_audio"): LOOK_RECALL,
    ("GET", "list_audio_chases"): VIEW,
    ("POST", "start_audio_chase"): LOOK_RECALL,
    ("POST", "stop_audio_chase"): LOOK_RECALL,

    # Raw levels
    ("GET", "get_channel_values"): VIEW,
    ("POST", "put_channel_values"): SHOW_EDIT,
    ("POST", "set_channel"): SHOW_EDIT,

    # Scenes
    ("GET", "list_templates"): VIEW,
    ("GET", "list_scenes"): VIEW,
    ("GET", "get_active_scene"): VIEW,
    ("GET", "describe_scene"): VIEW,
    ("POST", "save_scene"): SHOW_EDIT,
    ("POST", "snapshot_scene"): SHOW_EDIT,
    ("PATCH", "rename_scene"): SHOW_EDIT,
    ("DELETE", "delete_scene"): SHOW_EDIT,
    ("POST", "record_scene"): SHOW_EDIT,
    ("POST", "duplicate_scene"): SHOW_EDIT,
    ("PUT", "put_scene_levels"): SHOW_EDIT,
    ("POST", "replace_look"): SHOW_EDIT,

    # Groups
    ("GET", "list_groups"): VIEW,
    ("GET", "group_usage"): VIEW,
    ("POST", "create_group"): SHOW_EDIT,
    ("PATCH", "update_group"): SHOW_EDIT,
    ("DELETE", "delete_group"): SHOW_EDIT,
    ("POST", "add_fixtures_to_group"): SHOW_EDIT,
    ("DELETE", "remove_fixtures_from_group"): SHOW_EDIT,

    # Palettes
    ("GET", "list_palettes"): VIEW,
    ("GET", "describe_palette"): VIEW,
    ("POST", "create_palette"): SHOW_EDIT,
    ("POST", "create_palettes"): SHOW_EDIT,
    ("PATCH", "update_palette"): SHOW_EDIT,
    ("POST", "record_palette"): SHOW_EDIT,
    ("DELETE", "delete_palette"): SHOW_EDIT,

    # Chases and effects
    ("GET", "list_chases"): VIEW,
    ("GET", "describe_chase"): VIEW,
    ("POST", "create_chase"): SHOW_EDIT,
    ("DELETE", "delete_chase"): SHOW_EDIT,
    ("POST", "set_chase_tempo"): SHOW_EDIT,                 # rewrites the stored step times
    ("GET", "list_effects"): VIEW,
    ("GET", "get_effect"): VIEW,
    ("POST", "create_effect"): SHOW_EDIT,
    ("PATCH", "update_effect"): SHOW_EDIT,
    ("DELETE", "delete_effect"): SHOW_EDIT,

    # Cue lists and their songs
    ("GET", "list_cue_lists"): VIEW,
    ("GET", "describe_cue_list"): VIEW,
    ("POST", "create_cue_list"): SHOW_EDIT,
    ("PATCH", "update_cue_list"): SHOW_EDIT,
    ("DELETE", "delete_cue_list"): SHOW_EDIT,
    ("POST", "cue_save_as_scene"): SHOW_EDIT,
    ("GET", "cue_list_stack_cues"): VIEW,
    ("POST", "cue_list_to_cue_stack"): SHOW_EDIT,
    ("POST", "preview_cue_list"): SHOW_EDIT,                # the editor's scrubbing: unsaved cues, live
    ("POST", "preview_frames"): VIEW,                       # simulates, writes nothing
    ("GET", "cue_list_waveform"): VIEW,
    ("PUT", "put_cue_list_waveform"): SHOW_EDIT,
    ("DELETE", "delete_cue_list_waveform"): SHOW_EDIT,
    ("GET", "cue_list_audio"): VIEW,
    ("PUT", "put_cue_list_audio"): SHOW_EDIT,
    ("DELETE", "delete_cue_list_audio"): SHOW_EDIT,
    ("POST", "attach_cue_list_audio"): SHOW_EDIT,
    ("POST", "use_stored_song"): SHOW_EDIT,
    # The song library
    ("GET", "list_songs"): VIEW,
    ("GET", "song_file"): VIEW,
    ("DELETE", "delete_song"): SHOW_EDIT,
    ("POST", "prune_songs"): SHOW_EDIT,
    ("GET", "browse_music_folder"): SHOW_EDIT,              # names of files on the device
    ("POST", "import_music_folder_song"): SHOW_EDIT,
    ("PUT", "set_music_folder"): DEVICE_ADMIN,               # which folder on the device may be read

    # Cue stacks
    ("GET", "list_cue_stacks"): VIEW,
    ("GET", "describe_cue_stack"): VIEW,
    ("POST", "create_cue_stack"): SHOW_EDIT,
    ("PATCH", "update_cue_stack"): SHOW_EDIT,
    ("DELETE", "delete_cue_stack"): SHOW_EDIT,
    ("POST", "record_cue"): SHOW_EDIT,

    # Stage plan
    ("GET", "get_stage_layout"): VIEW,
    ("POST", "save_stage_layout"): SHOW_EDIT,
    ("GET", "stage_colors"): VIEW,
    ("GET", "get_stage_background"): VIEW,
    ("POST", "upload_stage_background"): SHOW_EDIT,
    ("DELETE", "delete_stage_background"): SHOW_EDIT,

    # MIDI mappings
    ("GET", "midi_devices"): VIEW,
    ("GET", "midi_monitor"): VIEW,
    ("GET", "midi_state"): VIEW,
    ("GET", "list_midi_mappings"): VIEW,
    ("POST", "create_midi_mapping"): SHOW_EDIT,
    ("PATCH", "update_midi_mapping"): SHOW_EDIT,
    ("DELETE", "delete_midi_mapping"): SHOW_EDIT,

    # Show snapshots
    ("GET", "list_snapshots"): VIEW,
    ("GET", "download_snapshot"): SHOW_EDIT,                # the whole show in one file
    ("POST", "save_snapshot"): SHOW_EDIT,
    ("POST", "upload_snapshot"): SHOW_EDIT,
    ("POST", "restore_snapshot"): SHOW_EDIT,
    ("DELETE", "delete_snapshot"): SHOW_EDIT,
    ("GET", "export_snapshot_with_songs"): SHOW_EDIT,       # the whole show and its songs
    ("POST", "import_snapshot_with_songs"): SHOW_EDIT,

    # AI
    ("POST", "handle_command"): AI_BUILD,
    ("POST", "handle_chat"): AI_BUILD,
    ("POST", "allow_stopped_action"): SHOW_EDIT,            # runs one exact Chat action past the flash limits
    ("POST", "suggest_cue_edit"): AI_BUILD,
    ("POST", "ai_scene"): AI_BUILD,
    ("GET", "list_conversations_route"): AI_BUILD,
    ("POST", "create_conversation_route"): AI_BUILD,
    ("GET", "search_conversations_route"): AI_BUILD,
    ("GET", "get_conversation_route"): AI_BUILD,
    ("DELETE", "delete_conversation_route"): AI_BUILD,
    ("POST", "fork_conversation_route"): AI_BUILD,
    ("GET", "get_chat_tool_settings"): AI_BUILD,            # the Chat tab shows what Chat can do
    ("PUT", "put_chat_tool_settings"): DEVICE_ADMIN,
    ("POST", "put_chat_tool_settings"): DEVICE_ADMIN,
    ("GET", "get_ai_models"): DEVICE_ADMIN,
    ("PUT", "put_ai_models"): DEVICE_ADMIN,
    ("POST", "put_ai_models"): DEVICE_ADMIN,
    ("GET", "get_ai_providers"): DEVICE_ADMIN,
    ("PUT", "put_ai_providers"): DEVICE_ADMIN,
    ("POST", "put_ai_providers"): DEVICE_ADMIN,

    # The rig: fixtures, their definitions, the DMX output
    ("GET", "list_fixtures"): VIEW,
    ("POST", "add_fixtures"): DEVICE_ADMIN,
    ("PATCH", "edit_fixture"): DEVICE_ADMIN,
    ("DELETE", "remove_fixture"): DEVICE_ADMIN,
    ("GET", "fixture_channels"): VIEW,
    ("POST", "reload_fixture_definitions"): DEVICE_ADMIN,
    ("GET", "list_fixture_profiles"): VIEW,
    ("GET", "get_fixture_profile"): VIEW,
    ("GET", "search_fixture_library"): VIEW,
    ("GET", "list_gobos"): VIEW,
    ("GET", "get_gobo"): VIEW,
    ("GET", "search_open_fixture_library"): DEVICE_ADMIN,   # goes out to the internet
    ("POST", "create_fixture_profile"): DEVICE_ADMIN,
    ("PUT", "update_fixture_profile"): DEVICE_ADMIN,
    ("DELETE", "delete_fixture_profile"): DEVICE_ADMIN,
    ("POST", "duplicate_fixture_profile"): DEVICE_ADMIN,
    ("POST", "import_fixture_profile"): DEVICE_ADMIN,
    ("POST", "import_open_fixture_library"): DEVICE_ADMIN,
    ("POST", "restore_fixture_profile"): DEVICE_ADMIN,
    ("POST", "put_back_fixture_profile"): DEVICE_ADMIN,
    ("POST", "empty_deleted_fixture_profiles"): DEVICE_ADMIN,
    ("POST", "apply_fixture_profiles"): DEVICE_ADMIN,       # restarts QLC+
    ("POST", "start_channel_test"): DEVICE_ADMIN,           # the profile editor's live test
    ("DELETE", "release_channel_test"): DEVICE_ADMIN,
    ("GET", "get_output"): VIEW,
    ("GET", "get_output_lines"): VIEW,
    ("GET", "get_output_interfaces"): VIEW,
    ("POST", "scan_artnet_nodes"): DEVICE_ADMIN,
    ("POST", "patch_output"): DEVICE_ADMIN,

    # Workspaces
    ("GET", "list_workspaces"): VIEW,
    ("GET", "get_current_workspace"): VIEW,
    ("GET", "export_workspace"): SHOW_EDIT,                 # the whole show file
    ("POST", "create_workspace"): DEVICE_ADMIN,
    ("POST", "import_workspace"): DEVICE_ADMIN,
    ("POST", "load_workspace"): DEVICE_ADMIN,
    ("DELETE", "delete_workspace"): DEVICE_ADMIN,

    # Diagnostics
    ("GET", "diagnostics_system"): VIEW,
    ("GET", "diagnostics_system_checks"): VIEW,
    ("GET", "diagnostics_response_times"): VIEW,
    ("GET", "diagnostics_integrity"): VIEW,
    ("GET", "diagnostics_version"): VIEW,
    ("GET", "diagnostics_summary"): VIEW,
    ("GET", "diagnostics_rf_history"): VIEW,
    ("GET", "get_rf_settings"): VIEW,
    ("POST", "set_rf_settings"): DEVICE_ADMIN,
    ("GET", "diagnostics_logs"): DEVICE_ADMIN,
    ("POST", "diagnostics_support_bundle"): DEVICE_ADMIN,   # logs, and the show and chats on request
    ("POST", "diagnostics_test_dmx"): DEVICE_ADMIN,

    # Connections, OSC and extensions
    ("GET", "list_connections"): DEVICE_ADMIN,              # addresses, and what the messages hold
    ("POST", "pair_connection"): DEVICE_ADMIN,
    # The trigger editor.
    ("GET", "list_bindings"): VIEW,
    ("POST", "create_binding"): SHOW_EDIT,
    ("PUT", "update_binding"): SHOW_EDIT,
    ("DELETE", "delete_binding"): SHOW_EDIT,
    ("POST", "test_binding"): SHOW_RUN,
    ("GET", "learn_binding"): SHOW_EDIT,
    ("POST", "learn_binding"): SHOW_EDIT,
    ("DELETE", "learn_binding"): SHOW_EDIT,
    ("GET", "osc_status"): DEVICE_ADMIN,
    ("GET", "osc_addresses"): VIEW,
    ("POST", "osc_settings"): DEVICE_ADMIN,
    ("POST", "osc_test"): DEVICE_ADMIN,
    ("GET", "list_extensions"): VIEW,
    ("GET", "extension_settings"): DEVICE_ADMIN,            # values may be keys
    ("PUT", "extension_settings"): DEVICE_ADMIN,
}

# Socket.IO messages reach the lights too, and have no route. Extension
# messages (``ext:...``) are unlisted, like extension routes.
SOCKET_EVENTS: dict[str, str] = {
    "connect": VIEW,
    "disconnect": VIEW,
    "latency_ping": VIEW,
    "flash_press": LOOK_RECALL,
    "flash_release": LOOK_RECALL,
}

# What each action of execute_lighting_action does. /api/action carries one,
# /api/batch up to twenty.
ACTIONS: dict[str, frozenset[str]] = {
    "adjust_brightness": frozenset({LOOK_RECALL}),
    "adjust_color": frozenset({LOOK_RECALL}),
    "color_temperature": frozenset({LOOK_RECALL}),
    "palette": frozenset({LOOK_RECALL}),
    "strobe": frozenset({LOOK_RECALL}),
    "fade": frozenset({LOOK_RECALL}),
    "apply_template": frozenset({LOOK_RECALL}),
    "activate_scene": frozenset({LOOK_RECALL}),
    "apply_palette": frozenset({LOOK_RECALL}),
    "start_chase": frozenset({LOOK_RECALL}),
    "stop_chase": frozenset({LOOK_RECALL}),
    "start_effect": frozenset({LOOK_RECALL}),
    "stop_effect": frozenset({LOOK_RECALL}),
    "audio_react": frozenset({LOOK_RECALL}),
    "audio_react_stop": frozenset({LOOK_RECALL}),
    "blackout": frozenset({SHOW_RUN}),
    "generate_scene": frozenset({AI_BUILD, LOOK_RECALL}),   # an AI call, then live
}


# The trigger editor's core actions (app._CORE_ACTIONS). An extension's
# action (an id with a dot) or one not listed is device.admin: the core
# can't know what it does.
BINDING_ACTIONS: dict[str, frozenset[str]] = {
    "scene": frozenset({LOOK_RECALL}),
    "palette": frozenset({LOOK_RECALL}),
    "effect_start": frozenset({LOOK_RECALL}),
    "effect_stop": frozenset({LOOK_RECALL}),
    "chase_start": frozenset({LOOK_RECALL}),
    "chase_stop": frozenset({LOOK_RECALL}),
    "cue_stack_go": frozenset({SHOW_RUN}),
    "cue_stack_back": frozenset({SHOW_RUN}),
    "cue_list_go": frozenset({SHOW_RUN}),
    "cue_list_stop": frozenset({SHOW_RUN}),
    "blackout": frozenset({SHOW_RUN}),
    "grand_master": frozenset({SHOW_RUN}),
}
# Routes whose body is a binding: Test runs its action now, and saving one
# lets it run later, so each needs what the action needs too.
_BINDING_ROUTES = frozenset({"test_binding", "create_binding", "update_binding"})


def binding_action_capabilities(body: object) -> frozenset[str]:
    action = body.get("action") if isinstance(body, dict) else None
    action_id = action.get("id") if isinstance(action, dict) else None
    known = BINDING_ACTIONS.get(action_id) if isinstance(action_id, str) else None
    return known or frozenset({UNKNOWN})


def capability(endpoint: str | None, method: str) -> str:
    """The tag of one route and method. Unlisted (an extension's route, a
    path that matches nothing, a new route nobody tagged) is device.admin."""
    method = (method or "").upper()
    return ROUTES.get(("GET" if method == "HEAD" else method, endpoint or ""), UNKNOWN)


def action_capabilities(action: object) -> frozenset[str]:
    """What one action needs. Unknown actions, and steps that aren't an
    action at all, are device.admin."""
    known = ACTIONS.get(action.strip()) if isinstance(action, str) else None
    return known or frozenset({UNKNOWN})


def required(endpoint: str | None, method: str, body: object = None) -> frozenset[str]:
    """Every capability one request needs. The route's tag, except for the
    routes that carry actions: those need what each of their actions needs,
    so a batch with one blackout and one colour needs both show.run and
    look.recall. The trigger editor's Test needs what its action needs, and
    saving a binding needs that as well as show.edit."""
    tag = capability(endpoint, method)
    data = body if isinstance(body, dict) else {}
    if endpoint == "handle_action" and tag != UNKNOWN:
        return action_capabilities(data.get("action"))
    if endpoint == "batch_action" and tag != UNKNOWN:
        steps = data.get("actions")
        if not isinstance(steps, list) or not steps:
            return frozenset({tag})            # refused with a 400: nothing runs
        return frozenset().union(*(
            action_capabilities(step.get("action") if isinstance(step, dict) else None) for step in steps))
    if endpoint in _BINDING_ROUTES and tag != UNKNOWN:
        if endpoint == "test_binding":
            return binding_action_capabilities(data)
        return frozenset({tag}) | binding_action_capabilities(data)
    return frozenset({tag})
