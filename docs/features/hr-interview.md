Latest change: suryanaik, 2026-12-17 — new HR interview (session mode `hr`), launched by the LMS with `interview_type=hr`.

# HR Interview

A separate, shorter interview on behaviour, attitude and communication. No technical questions. It uses the same page, voice, anti-cheat, reply check, report and LMS results as the technical interview; only the questions, scoring and limits differ.

## Files

- `hr_interview.py` — question list (common + per domain), turn plan, follow-up check, message building. No database or LLM calls of its own.
- `prompts/hr_interview.md` — Sia's HR persona. `eval_prompts/hr_interview.md` — HR scoring rules.
- `main.py` — `_build_hr_prompt()` (called by `build_interview_prompt`), `_parse_interview_type`, `_min_answers`, `_auto_end_reason`, `_drop_unscored`; HR branches use `hr_interview.is_hr(session)`.

## Starting one

`POST /api/lms/launch` with `interview_type=hr` (default `technical`; anything else → 400 `invalid_interview_type`). The session gets `mode: "hr"`; technical sessions keep `mode: "mock"`. `slot_start` works the same with the HR length. `GET /api/lms/quota?interview_type=hr` gives the HR count.

## Turns

- Greeting asks for an introduction, then one question per slot of `PLAN`: motivation, project ownership, teamwork, teammate situation (what would you do if a teammate…), self-awareness, deadline pressure, speaking up, career goals, cross-team, pressure and failure, learning, practical.
- The server picks the question (`pick_target`), stored as `target_subtopic` = `"<category> / <question>"`. Freshers and experienced students get different questions (`F:` / `E:`). A question from an earlier HR interview comes back only when no new question is left in any category (about the fourth interview).
- Follow-up: after an answer, a `gpt-4o-mini` check decides if the student's own part or the result is missing. At most one per question and 4 per interview. None on practical or closing questions, after "I don't know", or in the last 150 s.
- Near the end one practical question (location, shifts, salary…) is asked, then the closing question. The reply to it ends the interview with end reason `completed`; otherwise it ends on `time_limit`.
- Abusive language ends the interview (`abusive_behavior`); `mark_abuse` catches Sia's abuse line when the model leaves out the tag.
- Never asked: religion, caste, marriage, family, health, politics.

## Scoring

- Needs `hr_min_answers` main answers; practical and closing questions don't count and are never scored (`unscored` on the conversation entry).
- Scale 0–10 per question; answers with no real situation, step or personal reason get at most 4. Accent and grammar are ignored.
- `topic_breakdown`: Communication, Concrete examples, Self-awareness, Motivation, Professionalism. Pass mark `hr_pass_percentage`.

## Settings (Admin → Interview Settings)

| Key | Default | Range |
|---|---|---|
| `hr_session_minutes` | 15 | 5–60 |
| `hr_max_interviews_per_user` | 1 (free HR interviews) | 1–100 |
| `hr_pass_percentage` | 50 | 1–100 |
| `hr_min_answers` | 6 | 1–12 |

## Kept apart from technical interviews

- Limit: HR interviews don't use technical attempts and the reverse (`candidate_history.session_summary.mode`). An admin reset restarts both counts. Per-student HR limit: `POST /api/admin/interview-quota-set-limit` with `interview_type: "hr"` (stored in `user_interview_quota.max_hr_interviews`, NULL = the setting); the LMS raises it after an HR payment. Without `interview_type` it sets the technical limit as before. Missed slots (`interview-quota-consume`) count against technical only.
- Question memory and progress comparison use interviews of the same type only.
- LMS results: the existing `mode` column of `lms_interview_results` is `hr`. `/api/lms/batch-summary` counts technical interviews only.
- Admin: HR rows have an "HR" label; a student's headline score is the latest technical one.

New column: `user_interview_quota.max_hr_interviews` (nullable INTEGER, added by `schema.sql` at startup). No new tables.
