import logging
log = logging.getLogger('interview')
"""
VLSI Interview Platform — PostgreSQL Database Module
"""
import os
from contextlib import contextmanager
from secrets_proxy import get_secret

DATABASE_URL = get_secret("DATABASE_URL")

_pool = None
_db_available = False

# Constant key for the advisory lock that serializes schema creation across workers.
_SCHEMA_LOCK_KEY = 192837465


def init_db():
    """Initialize connection pool and create tables. Called once per worker at startup."""
    global _pool, _db_available
    if not DATABASE_URL:
        log.info("[DB] DATABASE_URL not set — running without database (in-memory only)")
        return

    # Step 1 — connect. DB availability hinges ONLY on a working connection, never on
    # whether THIS worker won the race to create the schema (see step 2).
    try:
        import psycopg
        from psycopg_pool import ConnectionPool

        _pool = ConnectionPool(
            conninfo=DATABASE_URL,
            min_size=1,
            max_size=10
        )
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        _db_available = True
    except ImportError:
        log.info("[DB] psycopg not installed — pip install psycopg[binary] psycopg_pool")
        return
    except Exception as e:
        log.error(f"[DB] PostgreSQL connection failed: {e}")
        log.info("[DB] Running without database (in-memory only)")
        return

    # Step 2 — create tables. With 4 workers booting together, concurrent
    # CREATE TABLE IF NOT EXISTS races on the system catalogs and raises in all but one
    # worker (e.g. 'duplicate key value violates unique constraint pg_type_typname_nsp_index').
    # Serialize the DDL with a transaction-scoped advisory lock so exactly one worker builds
    # the schema while the others wait and then no-op. A schema hiccup must NOT flip the DB
    # to unavailable — the connection above already proved it works.
    schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
    if os.path.exists(schema_path):
        try:
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                    with open(schema_path, "r", encoding="utf-8") as f:
                        cur.execute(f.read())
                conn.commit()
            log.info("[DB] PostgreSQL connected and schema ready")
        except Exception as e:
            log.info(f"[DB] schema init skipped ({e}) — assuming another worker created it")
    else:
        log.info("[DB] PostgreSQL connected (no schema.sql found)")


def is_available():
    return _db_available


@contextmanager
def get_conn():
    conn = _pool.getconn()
    try:
        yield conn
    finally:
        # Reads use psycopg's default (autocommit off), so a plain SELECT opens an
        # implicit transaction the callers never close. Roll it back here so the
        # connection returns to the pool IDLE instead of INTRANS/INERROR — otherwise
        # the pool rolls it back itself and logs a noisy warning on every read.
        # Writers commit before this runs, leaving the connection IDLE (a no-op here).
        try:
            if conn.info.transaction_status != 0:  # 0 == TransactionStatus.IDLE
                conn.rollback()
        except Exception:
            pass
        _pool.putconn(conn)


def get_or_create_candidate(candidate_key, candidate_name, domain="physical_design",
                            level="unknown", years_experience=0, expertise=None,
                            tools=None, education=""):
    """Returns candidate DB id. Creates if not exists, updates if exists."""
    if not _db_available:
        return None
    try:
        from psycopg.rows import dict_row
        with get_conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("""
                    INSERT INTO candidates (candidate_key, candidate_name, domain, level,
                                            years_experience, expertise, tools, education)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (candidate_key) DO UPDATE SET
                        candidate_name = EXCLUDED.candidate_name,
                        domain = EXCLUDED.domain,
                        level = EXCLUDED.level,
                        years_experience = EXCLUDED.years_experience,
                        expertise = EXCLUDED.expertise,
                        tools = EXCLUDED.tools,
                        education = EXCLUDED.education,
                        updated_at = NOW()
                    RETURNING id
                """, (candidate_key, candidate_name, domain, level, years_experience,
                      expertise or [], tools or [], education))
                conn.commit()
                return cur.fetchone()["id"]
    except Exception as e:
        log.error(f"[DB] get_or_create_candidate failed: {e}")
        return None


def save_active_session(session_id, session_data):
    """Save active session state (JSON data) to PostgreSQL."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO active_sessions (session_id, session_data, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (session_id) DO UPDATE SET
                        session_data = EXCLUDED.session_data,
                        updated_at = NOW()
                """, (session_id, json.dumps(session_data)))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] save_active_session failed: {e}")
        return False


def get_active_session(session_id):
    """Load active session state from PostgreSQL."""
    if not _db_available:
        return None
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT session_data FROM active_sessions WHERE session_id = %s", (session_id,))
                row = cur.fetchone()
                if row:
                    data = row[0]
                    if isinstance(data, str):
                        import json
                        return json.loads(data)
                    return data
                return None
    except Exception as e:
        log.error(f"[DB] get_active_session failed: {e}")
        return None


def active_session_exists(session_id):
    """Check if active session exists in PostgreSQL."""
    if not _db_available:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM active_sessions WHERE session_id = %s", (session_id,))
                return cur.fetchone() is not None
    except Exception as e:
        log.error(f"[DB] active_session_exists failed: {e}")
        return False


def list_active_sessions():
    """List all active sessions."""
    if not _db_available:
        return []
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT session_data FROM active_sessions ORDER BY updated_at DESC")
                rows = cur.fetchall()
                sessions_list = []
                for row in rows:
                    data = row[0]
                    if isinstance(data, str):
                        import json
                        data = json.loads(data)
                    sessions_list.append(data)
                return sessions_list
    except Exception as e:
        log.error(f"[DB] list_active_sessions failed: {e}")
        return []


def list_ended_sessions_needing_eval(grace_sec: int = 120, limit: int = 50):
    """Ended sessions with no evaluation (or one without a status, i.e. no score), untouched
    for at least grace_sec.
    The grace window keeps the sweeper from racing the foreground end-handler that
    just spawned its own eval thread."""
    if not _db_available:
        return []
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT session_data FROM active_sessions
                    WHERE session_data->>'phase' = 'ended'
                      AND (session_data->'evaluation' IS NULL
                           OR session_data->'evaluation' = 'null'::jsonb
                           -- an evaluation with no status (e.g. only a 'comparison') has no score
                           OR (jsonb_typeof(session_data->'evaluation') = 'object'
                               AND NOT (session_data->'evaluation' ? 'status')))
                      AND updated_at < NOW() - (%s || ' seconds')::interval
                    ORDER BY updated_at ASC
                    LIMIT %s
                """, (str(grace_sec), limit))
                out = []
                for (data,) in cur.fetchall():
                    if isinstance(data, str):
                        data = json.loads(data)
                    out.append(data)
                return out
    except Exception as e:
        log.error(f"[DB] list_ended_sessions_needing_eval failed: {e}")
        return []


def list_active_session_keys():
    """List all active session keys."""
    if not _db_available:
        return []
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT session_id FROM active_sessions")
                return [row[0] for row in cur.fetchall()]
    except Exception as e:
        log.error(f"[DB] list_active_session_keys failed: {e}")
        return []


def delete_active_session(session_id):
    """Remove an active session row. Called when an interview ends so the
    active_sessions table doesn't grow unbounded. Idempotent."""
    if not _db_available:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM active_sessions WHERE session_id = %s", (session_id,))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] delete_active_session failed: {e}")
        return False


def update_session_ai_detection(session_id, turn_index, detection):
    """Merge an ai_detection result into a single conversation turn via jsonb_set.
    A background thread calls this, so it must NOT rewrite the whole session blob —
    a full read-modify-write would race the foreground turn handler (lost updates,
    and json.dumps tearing on a concurrently-mutated dict). jsonb_set updates just
    the one path atomically in the DB."""
    if not _db_available:
        return False
    try:
        import json
        path = ["conversation", str(turn_index), "ai_detection"]
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE active_sessions
                    SET session_data = jsonb_set(session_data, %s::text[], %s::jsonb, true),
                        updated_at = NOW()
                    WHERE session_id = %s
                """, (path, json.dumps(detection), session_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] update_session_ai_detection failed: {e}")
        return False


def update_session_question_tags(session_id, turn_index, is_followup, is_scenario, qtype, concept="",
                                 subtopic=""):
    """Atomically write tag-classifier results onto a single conversation turn.
    Uses jsonb_set so it never races with the foreground turn handler."""
    if not _db_available:
        return False
    try:
        import json
        # Build the patch by chaining jsonb_set calls at the SQL level.
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE active_sessions
                    SET session_data = jsonb_set(
                        jsonb_set(
                        jsonb_set(
                            jsonb_set(
                                jsonb_set(session_data,
                                    %s::text[], %s::jsonb, true),
                                %s::text[], %s::jsonb, true),
                            %s::text[], %s::jsonb, true),
                        %s::text[], %s::jsonb, true),
                        %s::text[], %s::jsonb, true),
                        updated_at = NOW()
                    WHERE session_id = %s
                """, (
                    ["conversation", str(turn_index), "is_followup"], json.dumps(is_followup),
                    ["conversation", str(turn_index), "is_scenario"], json.dumps(is_scenario),
                    ["conversation", str(turn_index), "qtype"], json.dumps(qtype),
                    ["conversation", str(turn_index), "concept"], json.dumps(concept or ""),
                    ["conversation", str(turn_index), "subtopic"], json.dumps(subtopic or ""),
                    session_id,
                ))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] update_session_question_tags failed: {e}")
        return False


def update_session_expected_points(session_id, turn_index, points):
    """Atomically write expected_points onto a single conversation turn via jsonb_set."""
    if not _db_available:
        return False
    try:
        import json
        path = ["conversation", str(turn_index), "expected_points"]
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE active_sessions
                    SET session_data = jsonb_set(session_data, %s::text[], %s::jsonb, true),
                        updated_at = NOW()
                    WHERE session_id = %s
                """, (path, json.dumps(points), session_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] update_session_expected_points failed: {e}")
        return False


def get_session_expected_points(session_id, turn_index):
    """Read expected_points for a single turn directly from Postgres (bypasses cache)."""
    if not _db_available:
        return None
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT session_data->'conversation'->%s->'expected_points'
                    FROM active_sessions WHERE session_id = %s
                """, (str(turn_index), session_id))
                row = cur.fetchone()
                if row and row[0] is not None:
                    return row[0] if isinstance(row[0], list) else json.loads(row[0])
                return None
    except Exception as e:
        log.error(f"[DB] get_session_expected_points failed: {e}")
        return None


def append_session_obs_log(session_id, entry):
    """Atomically append one obs_log entry to a session via jsonb array append."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE active_sessions
                    SET session_data = jsonb_set(
                        session_data,
                        '{obs_log}',
                        COALESCE(session_data->'obs_log', '[]'::jsonb) || %s::jsonb,
                        true),
                        updated_at = NOW()
                    WHERE session_id = %s
                """, (json.dumps([entry]), session_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] append_session_obs_log failed: {e}")
        return False


def log_llm_call(session_id, step, model, input_tokens, output_tokens, latency_ms, cost_usd, status="success", error=""):
    """Write every LLM call to the llm_calls table for complete cost tracking."""
    if not _db_available:
        return
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO llm_calls (session_id, step, model, input_tokens, output_tokens, latency_ms, cost_usd, status, error)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (session_id or "", step, model, input_tokens, output_tokens, latency_ms, cost_usd, status, error))
                conn.commit()
    except Exception as e:
        log.warning(f"[DB] log_llm_call failed (non-fatal): {e}")


def get_cost_summary(days=30):
    """Aggregate cost from all sessions in Postgres obs_log, grouped by service type."""
    if not _db_available:
        return None
    try:
        import json as _json
        cutoff_sql = f"NOW() - INTERVAL '{int(days)} days'"
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    SELECT session_id, session_data->'obs_log' as obs,
                           session_data->'resume'->>'email' as email,
                           session_data->'resume'->>'domain' as domain,
                           session_data->>'turn' as turns,
                           session_data->>'started_at' as started_at,
                           session_data->>'duration_minutes' as duration
                    FROM active_sessions
                    WHERE updated_at >= {cutoff_sql}
                      AND session_data->'obs_log' IS NOT NULL
                      AND session_data->'obs_log' != 'null'::jsonb
                """)
                rows = cur.fetchall()

                # Also get non-session costs from llm_calls table
                cur.execute(f"""
                    SELECT COALESCE(SUM(cost_usd), 0), COUNT(*)
                    FROM llm_calls
                    WHERE created_at >= {cutoff_sql}
                      AND (session_id = '' OR session_id IS NULL)
                """)
                non_session_row = cur.fetchone()
                non_session_cost = float(non_session_row[0]) if non_session_row else 0
                non_session_calls = int(non_session_row[1]) if non_session_row else 0

        llm_total = stt_total = tts_total = rekog_total = 0
        session_count = 0
        per_session = []

        for row in rows:
            sid, obs_raw, email, domain, turns, started_at, duration = row
            obs = obs_raw if isinstance(obs_raw, list) else (_json.loads(obs_raw) if obs_raw else [])
            if not obs:
                continue
            s_llm = s_stt = s_tts = s_rekog = 0
            for entry in obs:
                cost = entry.get("cost_usd", 0) or 0
                step = (entry.get("step") or "").upper()
                if step.startswith("LLM"):
                    s_llm += cost
                elif step.startswith("STT"):
                    s_stt += cost
                elif step.startswith("TTS"):
                    s_tts += cost
                elif "REKOGNITION" in step or "REKOG" in step:
                    s_rekog += cost
            s_total = s_llm + s_stt + s_tts + s_rekog
            if s_total > 0:
                session_count += 1
                llm_total += s_llm
                stt_total += s_stt
                tts_total += s_tts
                rekog_total += s_rekog
                per_session.append({
                    "session_id": sid,
                    "email": email or "",
                    "domain": domain or "",
                    "turns": int(turns) if turns else 0,
                    "duration_minutes": round(float(duration), 1) if duration else 0,
                    "total_cost_usd": round(s_total, 6),
                    "llm_cost": round(s_llm, 6),
                    "stt_cost": round(s_stt, 6),
                    "tts_cost": round(s_tts, 6),
                    "rekognition_cost": round(s_rekog, 6),
                })

        grand_total = llm_total + stt_total + tts_total + rekog_total + non_session_cost
        per_session.sort(key=lambda x: x["total_cost_usd"], reverse=True)

        return {
            "days": days,
            "session_count": session_count,
            "grand_total_usd": round(grand_total, 6),
            "llm_total_usd": round(llm_total, 6),
            "stt_total_usd": round(stt_total, 6),
            "tts_total_usd": round(tts_total, 6),
            "rekognition_total_usd": round(rekog_total, 6),
            "non_session_cost_usd": round(non_session_cost, 6),
            "non_session_calls": non_session_calls,
            "avg_cost_per_session": round(grand_total / session_count, 6) if session_count else 0,
            "top_sessions": per_session[:20],
            "all_sessions": per_session,
        }
    except Exception as e:
        log.error(f"[DB] get_cost_summary failed: {e}")
        return None


def get_app_config(key):
    """Read shared app config (e.g. runtime LLM/TTS/STT settings). None on miss."""
    if not _db_available:
        return None
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT config_value FROM app_config WHERE config_key = %s", (key,))
                row = cur.fetchone()
                if row:
                    val = row[0]
                    if isinstance(val, str):
                        import json
                        return json.loads(val)
                    return val
                return None
    except Exception as e:
        log.error(f"[DB] get_app_config failed: {e}")
        return None


def save_app_config(key, value):
    """Upsert shared app config. Durable source of truth across workers/restarts."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO app_config (config_key, config_value, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (config_key) DO UPDATE SET
                        config_value = EXCLUDED.config_value,
                        updated_at = NOW()
                """, (key, json.dumps(value)))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] save_app_config failed: {e}")
        return False


def set_app_config_entry(key, entry_key, value):
    """Set ONE entry inside a JSON-object config value (insert the config row if missing).
    Atomic per entry, so two admins saving different entries never overwrite each other."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO app_config (config_key, config_value, updated_at)
                    VALUES (%s, jsonb_build_object(%s::text, %s::jsonb), NOW())
                    ON CONFLICT (config_key) DO UPDATE SET
                        config_value = COALESCE(app_config.config_value, '{}'::jsonb)
                                       || jsonb_build_object(%s::text, %s::jsonb),
                        updated_at = NOW()
                """, (key, entry_key, json.dumps(value), entry_key, json.dumps(value)))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] set_app_config_entry({key}) failed: {e}")
        return False


def delete_app_config_entry(key, entry_key):
    """Remove ONE entry from a JSON-object config value."""
    if not _db_available:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""UPDATE app_config SET config_value = config_value - %s::text, updated_at = NOW()
                               WHERE config_key = %s""", (entry_key, key))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] delete_app_config_entry({key}) failed: {e}")
        return False


def save_session_evaluation(session_id, evaluation):
    """Merge the end-of-interview evaluation into the session blob via jsonb_set.
    The evaluation runs in a background thread, so it targets ONLY the top-level
    'evaluation' key rather than rewriting the whole blob — a full read-modify-write
    would race the foreground turn handler and the ai_detection writer.
    A 'comparison' already stored (written by its own background job, which may finish
    first) is kept unless the new evaluation carries its own."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE active_sessions
                    SET session_data = jsonb_set(session_data, '{evaluation}',
                            jsonb_strip_nulls(jsonb_build_object(
                                'comparison', session_data #> '{evaluation,comparison}'))
                            || %s::jsonb, true),
                        updated_at = NOW()
                    WHERE session_id = %s
                """, (json.dumps(evaluation), session_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] save_session_evaluation failed: {e}")
        return False


def save_session_comparison(session_id, comparison):
    """Set ONLY evaluation.comparison (creating 'evaluation' if missing). The comparison runs
    in its own background thread; writing the whole evaluation from its stale in-memory copy
    wiped a score saved a few seconds earlier."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE active_sessions
                    SET session_data = jsonb_set(session_data, '{evaluation}',
                            COALESCE(session_data->'evaluation', '{}'::jsonb)
                            || jsonb_build_object('comparison', %s::jsonb), true),
                        updated_at = NOW()
                    WHERE session_id = %s
                """, (json.dumps(comparison), session_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] save_session_comparison failed: {e}")
        return False


def append_session_obs(session_id, entry):
    """Append one observability entry to the session's obs_log via jsonb concat.
    Each UPDATE takes the row lock, so concurrent appends serialize and none are
    lost — unlike a full-blob writeback, which would clobber the rest of the session."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE active_sessions
                    SET session_data = jsonb_set(
                            session_data, '{obs_log}',
                            COALESCE(session_data->'obs_log', '[]'::jsonb) || %s::jsonb, true),
                        updated_at = NOW()
                    WHERE session_id = %s
                """, (json.dumps([entry]), session_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] append_session_obs failed: {e}")
        return False


def save_candidate_history(email, session_id, session_summary):
    """Save a single session summary to candidate history in PostgreSQL."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO candidate_history (email, session_id, session_summary, created_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (session_id) DO UPDATE SET
                        email = EXCLUDED.email,
                        session_summary = EXCLUDED.session_summary
                """, (email, session_id, json.dumps(session_summary)))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] save_candidate_history failed: {e}")
        return False


def update_candidate_history_key(session_id, key, value):
    """Set one key of an earlier interview's history summary (used to fill concepts_asked /
    subtopics_asked once for interviews saved before that tagging existed)."""
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""UPDATE candidate_history
                               SET session_summary = session_summary || jsonb_build_object(%s::text, %s::jsonb)
                               WHERE session_id = %s""", (key, json.dumps(value), session_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] update_candidate_history_key({key}) failed: {e}")
        return False


def get_candidate_history(email):
    """Load candidate history from PostgreSQL."""
    if not _db_available:
        return []
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT session_summary FROM candidate_history "
                            "WHERE LOWER(TRIM(email)) = LOWER(TRIM(%s)) ORDER BY created_at ASC", (email,))
                rows = cur.fetchall()
                history = []
                for row in rows:
                    summary = row[0]
                    if isinstance(summary, str):
                        import json
                        summary = json.loads(summary)
                    history.append(summary)
                return history
    except Exception as e:
        log.error(f"[DB] get_candidate_history failed: {e}")
        return []



# ── Face References ──────────────────────────────────────────────────────

def save_face_reference(email, face_image_bytes, liveness_confidence=0, wearing_glasses=False):
    """Store or update a candidate's face reference image (bytes) keyed by email."""
    if not _pool:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO face_references (email, face_image, liveness_confidence, wearing_glasses, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (email) DO UPDATE SET
                        face_image = EXCLUDED.face_image,
                        liveness_confidence = EXCLUDED.liveness_confidence,
                        wearing_glasses = EXCLUDED.wearing_glasses,
                        updated_at = NOW()
                """, (email, face_image_bytes, liveness_confidence, wearing_glasses))
                conn.commit()
        log.info(f"[DB] Face reference saved for {email} ({len(face_image_bytes)} bytes, glasses={wearing_glasses})")
        return True
    except Exception as e:
        log.error(f"[DB] save_face_reference failed: {e}")
        return False


def get_face_reference(email):
    """Retrieve a candidate's face reference image bytes. Returns (bytes, confidence, wearing_glasses) or (None, 0, False)."""
    if not _pool:
        return None, 0, False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT face_image, liveness_confidence, wearing_glasses FROM face_references WHERE email = %s", (email,))
                row = cur.fetchone()
            if row:
                face_bytes = bytes(row[0]) if row[0] else None
                return face_bytes, float(row[1] or 0), bool(row[2])
            return None, 0, False
    except Exception as e:
        log.error(f"[DB] get_face_reference failed: {e}")
        return None, 0, False


# ── Expert Reviews ──────────────────────────────────────────────────────

def save_expert_review(review_id, session_id, turn_number, reviewer_name="unknown",
                       reviewer_domain="", reviewer_expertise="", ai_score=0,
                       human_score=0, verdict="", feedback="", error_flags=None):
    if not _db_available:
        return False
    try:
        import json
        score_delta = round(human_score - ai_score, 2)
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO expert_reviews
                        (review_id, session_id, turn_number, reviewer_name, reviewer_domain,
                         reviewer_expertise, ai_score, human_score, score_delta, verdict,
                         feedback, error_flags)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (review_id) DO NOTHING
                """, (review_id, session_id, turn_number, reviewer_name, reviewer_domain,
                      reviewer_expertise, ai_score, human_score, score_delta, verdict,
                      feedback, json.dumps(error_flags or [])))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] save_expert_review failed: {e}")
        return False


def list_expert_reviews(session_id=None, limit=100):
    if not _db_available:
        return []
    try:
        from psycopg.rows import dict_row
        with get_conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                if session_id is not None:
                    cur.execute("""
                        SELECT * FROM expert_reviews WHERE session_id = %s
                        ORDER BY reviewed_at DESC LIMIT %s
                    """, (session_id, limit))
                else:
                    cur.execute("SELECT * FROM expert_reviews ORDER BY reviewed_at DESC LIMIT %s", (limit,))
                return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        log.error(f"[DB] list_expert_reviews failed: {e}")
        return []


# ── Cognition AI ────────────────────────────────────────────────────────

def save_cognition_signal(signal_type, severity, domain="", level="",
                          session_id="", turn_number=0, evidence=None):
    if not _db_available:
        return None
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO cognition_signals
                        (signal_type, severity, domain, level, session_id, turn_number, evidence)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                """, (signal_type, severity, domain, level, session_id, turn_number,
                      json.dumps(evidence or {})))
                conn.commit()
                return cur.fetchone()[0]
    except Exception as e:
        log.error(f"[DB] save_cognition_signal failed: {e}")
        return None


def list_cognition_signals(signal_type=None, domain=None, level=None,
                           severity=None, since=None, limit=200):
    if not _db_available:
        return []
    try:
        from psycopg.rows import dict_row
        clauses, params = [], []
        if signal_type:
            clauses.append("signal_type = %s"); params.append(signal_type)
        if domain:
            clauses.append("domain = %s"); params.append(domain)
        if level:
            clauses.append("level = %s"); params.append(level)
        if severity:
            clauses.append("severity = %s"); params.append(severity)
        if since:
            clauses.append("created_at >= %s"); params.append(since)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with get_conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(f"SELECT * FROM cognition_signals {where} ORDER BY created_at DESC LIMIT %s", params)
                return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        log.error(f"[DB] list_cognition_signals failed: {e}")
        return []


def cognition_signal_summary():
    if not _db_available:
        return []
    try:
        from psycopg.rows import dict_row
        with get_conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("""
                    SELECT signal_type, severity, domain, level, COUNT(*) as count,
                           MAX(created_at) as latest
                    FROM cognition_signals
                    GROUP BY signal_type, severity, domain, level
                    ORDER BY count DESC
                """)
                return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        log.error(f"[DB] cognition_signal_summary failed: {e}")
        return []


def count_recent_signals(domain, level, hours=24):
    if not _db_available:
        return 0
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT COUNT(*) FROM cognition_signals
                    WHERE domain = %s AND level = %s
                      AND created_at >= NOW() - (%s || ' hours')::interval
                """, (domain, level, str(hours)))
                return cur.fetchone()[0]
    except Exception as e:
        log.error(f"[DB] count_recent_signals failed: {e}")
        return 0


def save_cognition_diagnosis(domain, level, signal_ids, prompt_section,
                             problem, suggestion):
    if not _db_available:
        return None
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO cognition_diagnoses
                        (domain, level, signal_ids, prompt_section, problem, suggestion)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id
                """, (domain, level, signal_ids, prompt_section, problem, suggestion))
                conn.commit()
                return cur.fetchone()[0]
    except Exception as e:
        log.error(f"[DB] save_cognition_diagnosis failed: {e}")
        return None


def list_cognition_diagnoses(status=None, domain=None, limit=100):
    if not _db_available:
        return []
    try:
        from psycopg.rows import dict_row
        clauses, params = [], []
        if status:
            clauses.append("status = %s"); params.append(status)
        if domain:
            clauses.append("domain = %s"); params.append(domain)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with get_conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(f"SELECT * FROM cognition_diagnoses {where} ORDER BY created_at DESC LIMIT %s", params)
                return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        log.error(f"[DB] list_cognition_diagnoses failed: {e}")
        return []


def update_diagnosis_status(diagnosis_id, status):
    if not _db_available:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                resolved = "NOW()" if status in ("applied", "dismissed") else "NULL"
                cur.execute(f"""
                    UPDATE cognition_diagnoses
                    SET status = %s, resolved_at = {resolved}
                    WHERE id = %s
                """, (status, diagnosis_id))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] update_diagnosis_status failed: {e}")
        return False


def get_cognition_state(key):
    if not _db_available:
        return None
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT state_value FROM cognition_state WHERE state_key = %s", (key,))
                row = cur.fetchone()
                if row:
                    val = row[0]
                    if isinstance(val, str):
                        import json
                        return json.loads(val)
                    return val
                return None
    except Exception as e:
        log.error(f"[DB] get_cognition_state failed: {e}")
        return None


def save_cognition_state(key, value):
    if not _db_available:
        return False
    try:
        import json
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO cognition_state (state_key, state_value, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (state_key) DO UPDATE SET
                        state_value = EXCLUDED.state_value,
                        updated_at = NOW()
                """, (key, json.dumps(value)))
                conn.commit()
                return True
    except Exception as e:
        log.error(f"[DB] save_cognition_state failed: {e}")
        return False


def list_sessions_since(since_ts, limit=200):
    """Fetch ended sessions updated after a timestamp. For cognition sweeper."""
    if not _db_available:
        return []
    try:
        import json as _json
        from datetime import datetime, timezone
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT session_id, session_data FROM active_sessions
                    WHERE session_data->>'phase' = 'ended'
                      AND updated_at >= %s
                    ORDER BY updated_at ASC LIMIT %s
                """, (since_ts, limit))
                out = []
                for sid, data in cur.fetchall():
                    if isinstance(data, str):
                        data = _json.loads(data)
                    out.append((sid, data))
                return out
    except Exception as e:
        log.error(f"[DB] list_sessions_since failed: {e}")
        return []


def get_recent_score_drift_stats(hours=168):
    """Average absolute score_delta from expert reviews in the last N hours."""
    if not _db_available:
        return {}
    try:
        from psycopg.rows import dict_row
        with get_conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("""
                    SELECT er.reviewer_domain as domain,
                           AVG(ABS(er.score_delta)) as avg_delta,
                           COUNT(*) as review_count
                    FROM expert_reviews er
                    WHERE er.reviewed_at >= NOW() - (%s || ' hours')::interval
                    GROUP BY er.reviewer_domain
                """, (str(hours),))
                return {r["domain"]: dict(r) for r in cur.fetchall()}
    except Exception as e:
        log.error(f"[DB] get_recent_score_drift_stats failed: {e}")
        return {}


# ═══════════════════════════════════════════════════════════════════
# INTERVIEW LIMIT (per-student count, stored on user_interview_quota)
# ═══════════════════════════════════════════════════════════════════

# Callers pass emails already trimmed + lower-cased (main._norm_email). Older
# candidate_history / user_interview_quota rows may be mixed-case, so those are
# matched with LOWER(TRIM(...)). Used attempts = interviews with >=1 answer
# (legacy rows fall back to "turns") + recorded consumptions (missed slots),
# each counted only if it happened after the student's last reset.
_KEY = "LOWER(TRIM({col}))"

_USAGE_SQL = f"""
    SELECT
      q.email,
      (SELECT COUNT(*) FROM candidate_history h
        WHERE {_KEY.format(col='h.email')} = q.email
          AND COALESCE((h.session_summary->>'answered')::int, (h.session_summary->>'turns')::int, 0) >= 1
          AND COALESCE(h.session_summary->>'mode', '') <> 'hr'
          AND (q.reset_at IS NULL OR h.created_at > q.reset_at)) AS interviews,
      (SELECT COUNT(*) FROM interview_quota_consumptions c
        WHERE c.email = q.email
          AND (q.reset_at IS NULL OR c.occurred_at > q.reset_at)) AS missed_slots,
      q.max_interviews, q.reset_at,
      (SELECT MAX(h.created_at) FROM candidate_history h
        WHERE {_KEY.format(col='h.email')} = q.email) AS last_interview_at
    FROM (
      SELECT e.email,
             (SELECT u.max_interviews FROM user_interview_quota u
               WHERE {_KEY.format(col='u.email')} = e.email ORDER BY u.updated_at DESC LIMIT 1) AS max_interviews,
             (SELECT u.interviews_reset_at FROM user_interview_quota u
               WHERE {_KEY.format(col='u.email')} = e.email ORDER BY u.updated_at DESC LIMIT 1) AS reset_at
      FROM ({{emails}}) e
    ) q
"""


def get_interview_usage(email):
    """Return (used, limit_override). used includes missed slots; limit_override None = global default."""
    if not _db_available:
        return 0, None
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(_USAGE_SQL.replace("{emails}", "SELECT %s::text AS email"), (email,))
                _, interviews, missed, limit_override, _, _ = cur.fetchone()
                return (interviews or 0) + (missed or 0), limit_override
    except Exception as e:
        log.error(f"[DB] get_interview_usage failed: {e}")
        return 0, None


def get_hr_interview_usage(email):
    """(used, limit_override) for HR interviews: HR interviews with >=1 answer since the student's
    last reset, and the per-student HR limit (None = global default). Counted apart from the above."""
    if not _db_available:
        return 0, None
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    SELECT (SELECT COUNT(*) FROM candidate_history h
                    WHERE {_KEY.format(col='h.email')} = %s AND h.session_summary->>'mode' = 'hr'
                      AND COALESCE((h.session_summary->>'answered')::int, 0) >= 1
                      AND h.created_at > COALESCE((SELECT MAX(u.interviews_reset_at) FROM user_interview_quota u
                                                   WHERE {_KEY.format(col='u.email')} = %s), '-infinity')),
                           (SELECT u.max_hr_interviews FROM user_interview_quota u
                             WHERE {_KEY.format(col='u.email')} = %s ORDER BY u.updated_at DESC LIMIT 1)
                """, (email, email, email))
                used, limit_override = cur.fetchone()
                return used or 0, limit_override
    except Exception as e:
        log.error(f"[DB] get_hr_interview_usage failed: {e}")
        return 0, None


def list_interview_usage(limit=500):
    """Every student with an interview, a limit row or a missed slot."""
    if not _db_available:
        return []
    try:
        from psycopg.rows import dict_row
        emails = f"""
            SELECT {_KEY.format(col='email')} AS email FROM candidate_history
            UNION SELECT {_KEY.format(col='email')} FROM user_interview_quota
            UNION SELECT email FROM interview_quota_consumptions
        """
        with get_conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(f"SELECT * FROM ({_USAGE_SQL.replace('{emails}', emails)}) x "
                            "ORDER BY last_interview_at DESC NULLS LAST LIMIT %s", (limit,))
                return [{**r, "used": r["interviews"] + r["missed_slots"]} for r in cur.fetchall()]
    except Exception as e:
        log.error(f"[DB] list_interview_usage failed: {e}")
        return []


def _upsert_quota_row(cur, email, column, value_sql, params=()):
    """Set one column on the student's quota row, matching old mixed-case rows too."""
    cur.execute(f"UPDATE user_interview_quota SET {column} = {value_sql}, updated_at = NOW() "
                f"WHERE {_KEY.format(col='email')} = %s", (*params, email))
    if cur.rowcount == 0:
        cur.execute(f"INSERT INTO user_interview_quota (email, {column}) VALUES (%s, {value_sql})",
                    (email, *params))


def admin_reset_interviews(email):
    """Start the student's count over from now. History and missed-slot rows are kept."""
    if not _db_available:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                _upsert_quota_row(cur, email, "interviews_reset_at", "NOW()")
                conn.commit()
                log.info(f"[Limit] Admin reset interview count for {email}")
                return True
    except Exception as e:
        log.error(f"[DB] admin_reset_interviews failed: {e}")
        return False


def admin_set_interview_limit(email, max_interviews, hr=False):
    """Set a per-student limit (hr=True: the HR interview limit); None clears it back to the global default."""
    if not _db_available:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                _upsert_quota_row(cur, email, "max_hr_interviews" if hr else "max_interviews", "%s", (max_interviews,))
                conn.commit()
                log.info(f"[Limit] Admin set {'HR ' if hr else ''}interview limit for {email} to {max_interviews}")
                return True
    except Exception as e:
        log.error(f"[DB] admin_set_interview_limit failed: {e}")
        return False


def consumption_exists(ref):
    if not _db_available:
        return False
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM interview_quota_consumptions WHERE ref = %s", (ref,))
                return cur.fetchone() is not None
    except Exception as e:
        log.error(f"[DB] consumption_exists failed: {e}")
        raise


def record_consumption(email, ref, reason, occurred_at):
    """Insert one used attempt. Returns False if this ref was already recorded."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO interview_quota_consumptions (email, ref, reason, occurred_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (ref) DO NOTHING
            """, (email, ref, reason, occurred_at))
            conn.commit()
            inserted = cur.rowcount == 1
    if inserted:
        log.info(f"[Limit] Recorded used attempt for {email} ({reason}, ref={ref})")
    return inserted
