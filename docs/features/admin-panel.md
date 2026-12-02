Latest change: suryanaik, 2026-12-01 — cost tracking: real OpenAI token usage on the live question path, cached prompt tokens priced at the discounted rate, and the reply check and STT word fix now record their cost (steps `LLM_reply_check`, `LLM_stt_fix`).

# Admin Panel

`templates/admin.html`, served at `/admin`; data from `require_admin` endpoints in `main.py`.

## Sessions (`sec-sessions`)

- Data: `GET /api/admin/sessions` (every session in `active_sessions`, newest first; each row carries `resume.email`).
- Stat cards (total / active / completed / high risk) count sessions, not students.
- Table: one row per student, keyed by `resume.email` (trimmed, lower-cased; falls back to candidate name when there is no email). The student row shows name + email, number of interviews, latest domain/level, "N Live" if any interview is running, the latest scored interview's score, total questions and minutes, the highest risk count, and the latest start time.
- Clicking a student row toggles the drop-down of that student's interviews (`toggleSessionGroup`, open state kept in `OPEN_SESSION_GROUPS` while the page is open). Each interview row (`sessionRowHtml`) shows the session id, phase, score, questions, duration, risk, trajectory and start date/time; clicking it opens the session detail (`openSessionDetail` → anti-cheat detail view).

## Curriculum (`sec-curriculum`)

- Script: `static/admin_curriculum.js` (loaded at the end of `admin.html`; `loadCurriculum()` runs when the section opens).
- Data: `GET /api/admin/curriculum` — every domain's active sub-topics (module groups) with `points` (trainer-saved, else the draft from `curriculum_points.py`), `draft_points`, `status` (`draft` / `approved` / `needs_change`), `note`, `edited` (points differ from the draft), `updated_by`, `updated_at`.
- Save one sub-topic: `POST /api/admin/curriculum/points` `{subtopic, points: [1-8 strings ≤200 chars], status, note}`; "Needs change" requires a note. Reset to the draft: `POST /api/admin/curriculum/reset` `{subtopic}`.
- Storage: existing `app_config` table, key `curriculum_review` — a JSON object with one entry per reviewed sub-topic, written per entry (`database.set_app_config_entry` / `delete_app_config_entry`) so two trainers saving different sub-topics never overwrite each other. No new table or column.
- UI: domain tabs with "approved x/y", progress bar, filter (all / not reviewed / needs change / approved / edited), search over sub-topic names and points; per sub-topic a points box (one per line), a note, Save / Save & approve / Needs change / Reset to draft.
- Effect on interviews: `main._key_points()` uses the saved points (cache 60 s). The status is review tracking only — draft points are used until edited.
- A sub-topic id shared by two domains (e.g. `SL / Topic1_Linux_OS_Basics`) has one shared entry.

## Cost tracking (Observability)

- Every paid call adds an `obs_log` entry on the session (`_obs_entry` in `main.py`); the admin cost views sum `cost_usd` per step. Steps not in `_OBS_STEP_ORDER` / `_ORDER` are still shown.
- LLM cost: `_calc_llm_cost(model, input, output, cache_read, cache_write)` with `_LLM_PRICING` (per 1M tokens). `input_tokens` is the uncached part; cached tokens are billed at 0.25x (gpt-4.1), 0.5x (gpt-4o), 0.1x (gpt-5, Bedrock Claude); Bedrock cache writes 1.25x.
- OpenAI usage: `_openai_usage` splits `prompt_tokens` into uncached + `cached_tokens`. The live question path (`stream_llm`) asks OpenAI for the real usage (`stream_options.include_usage`) and returns it in `usage_out`; it no longer estimates tokens.
- STT: OpenAI token usage from the transcription response ($1.25 / $5 per 1M for gpt-4o-mini-transcribe). TTS: `_TTS_PRICING` per 1K characters (Inworld $0.015). Rekognition $0.001 per image.
- Steps: LLM_question, LLM_greeting, LLM_expected_points, LLM_tag_classify, LLM_ai_detect, LLM_reply_check, LLM_stt_fix, LLM_evaluation, STT, TTS, TTS_greeting, Rekognition. Resume parsing goes to the separate `llm_calls` log, not the interview total.

## Other sections touched recently

- Configuration → Interview Settings (`sec-interviewsettings`): session minutes, interviews per student, pass percentage — see `lms-integration.md`.
- Credits: per-student interview limits, resets and missed LMS slots — see `lms-integration.md`.
