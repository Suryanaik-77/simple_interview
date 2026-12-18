"""
Simple Interview Agent — Voice AI Mock Interview
Everything from the monolith EXCEPT: strategy engine, repetition guard,
question pipeline, evaluation pipeline, evaluation validator.

Question generation: conversation history + resume → LLM → next question.
That's it. No complex routing.
"""
import warnings
warnings.filterwarnings("ignore", module="sklearn")
import os, time, json, re, secrets, tempfile, base64, threading, smtplib, logging
from concurrent.futures import ThreadPoolExecutor
_tts_executor = ThreadPoolExecutor(max_workers=2)
from logging.handlers import RotatingFileHandler
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from urllib.parse import quote
from secrets_proxy import get_secret

from fastapi import FastAPI, File, UploadFile, HTTPException, Form, Depends, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from jose import JWTError, jwt
import requests as http_requests

# ── Logging ─────────────────────────────────────────────────────────────
_log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(_log_dir, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        RotatingFileHandler(
            os.path.join(_log_dir, "app.log"),
            maxBytes=10 * 1024 * 1024,  # 10 MB per file
            backupCount=5,              # keep 5 rotated files (50 MB total max)
        ),
        logging.StreamHandler(),        # also print to stdout
    ],
)
log = logging.getLogger("interview")

# ── App ──────────────────────────────────────────────────────────────────
app = FastAPI(title="Simple Interview Agent")

_ALLOWED_ORIGINS = [
    "https://mockin.eduspark.sumedhait.com",
    "https://eduspark.sumedhait.com",
    "https://stage-lms.sumedhait.com",
    "https://lms.sumedhait.com",
    "http://localhost:8001",
    "http://localhost:3000",
]
app.add_middleware(CORSMiddleware, allow_origins=_ALLOWED_ORIGINS, allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def permissions_policy_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["Permissions-Policy"] = 'camera=(self "https://eduspark.sumedhait.com"), microphone=(self "https://eduspark.sumedhait.com")'
    return response


@app.exception_handler(RequestValidationError)
async def _log_validation_error(request: Request, exc: RequestValidationError):
    """FastAPI rejects a bad request BEFORE the endpoint body runs, so a 422 leaves
    no trace in the endpoint's own logging. Log what actually arrived — for multipart
    posts, the field names and whether each part came through as a file or a string.
    This is what tells us apart 'LMS omitted user_face' from 'LMS sent it as a plain
    form field / under another name', which look identical in the 422 response."""
    try:
        form = await request.form()
        fields = ", ".join(
            f"{k}=<file {getattr(v, 'filename', None)!r}>" if hasattr(v, "filename")
            else f"{k}=<str len={len(str(v))}>"
            for k, v in form.multi_items()
        ) or "(no form fields)"
    except Exception as e:
        fields = f"(form unreadable: {e})"
    log.warning(f"[422] {request.method} {request.url.path} — received: {fields} | errors: {exc.errors()}")
    # jsonable_encoder is required: exc.errors() embeds a ValueError in ctx for some
    # error types, and json.dumps on that raises — turning every 422 into a 500.
    return JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)

# Serve static files (face-liveness bundle, etc.)
_static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

# ── Config ───────────────────────────────────────────────────────────────
OPENAI_API_KEY = get_secret("OPENAI_API_KEY")
DEEPGRAM_API_KEY = get_secret("DEEPGRAM_API_KEY")
INWORLD_API_KEY = get_secret("INWORLD_API_KEY")
INWORLD_VOICE_ID = get_secret("INWORLD_VOICE_ID", "Sarah")
INWORLD_MODEL_ID = get_secret("INWORLD_MODEL_ID", "inworld-tts-1.5-mini")
KUGEL_API_KEY = get_secret("KUGEL_API_KEY")
KUGEL_MODEL_ID = get_secret("KUGEL_MODEL_ID", "kugel-2.5")
KUGEL_SAMPLE_RATE = int(get_secret("KUGEL_SAMPLE_RATE", "24000"))
XAI_API_KEY = get_secret("XAI_API_KEY")
CEREBRAS_API_KEY = get_secret("CEREBRAS_API_KEY")
JWT_SECRET = get_secret("JWT_SECRET") or secrets.token_hex(32)
ADMIN_USER = get_secret("ADMIN_USER", "admin")
ADMIN_PASS = get_secret("ADMIN_PASS", "admin123")
SMTP_HOST = get_secret("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(get_secret("SMTP_PORT", "587"))
SMTP_USER = get_secret("SMTP_USER")
SMTP_PASS = get_secret("SMTP_PASS")
ADMIN_EMAIL = get_secret("ADMIN_EMAIL", "gsuryanaik7@gmail.com")
SAPLING_API_KEY = get_secret("SAPLING_API_KEY")
LMS_API_KEY = get_secret("LMS_API_KEY", "")            # shared secret for LMS → interview API
LMS_REDIRECT_URL = get_secret("LMS_REDIRECT_URL", "https://stage-lms.sumedhait.com/administrator/1/ai-mock-interview")

SUPPORTED_DOMAINS = {
    "physical_design": "Physical Design",
    "analog_layout": "Analog Layout",
    "design_verification": "Design Verification",
}
# LMS sends these aliases — map them to supported domains
DOMAIN_ALIASES = {
    "analog_design": "analog_layout",
}

from openai import OpenAI
openai_client = OpenAI(api_key=OPENAI_API_KEY)

xai_client = None
if XAI_API_KEY:
    xai_client = OpenAI(api_key=XAI_API_KEY, base_url="https://api.x.ai/v1")

cerebras_client = None
if CEREBRAS_API_KEY:
    cerebras_client = OpenAI(api_key=CEREBRAS_API_KEY, base_url="https://api.cerebras.ai/v1")
    log.info("Cerebras LLM ready.")

bedrock_client = None
rekognition_client = None
try:
    import boto3
    bedrock_client = boto3.client("bedrock-runtime", region_name=os.getenv("AWS_DEFAULT_REGION", "us-east-1"))
    rekognition_client = boto3.client("rekognition", region_name=os.getenv("AWS_DEFAULT_REGION", "us-east-1"))
    log.info("AWS Rekognition client ready.")
except: pass

# ── Runtime Config ───────────────────────────────────────────────────────
RUNTIME_CONFIG = {
    "tts_enabled": True,
    "tts_provider": "deepgram",
    "tts_voice": "aura-asteria-en",
    "stt_provider": "openai",
    "stt_model": "gpt-4o-mini-transcribe",
    "qgen_model": "gpt-4o-mini",
    "eval_model": "gpt-4o-mini",
    "cognition_model": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "voice_verification_enabled": True,
}
import database
database.init_db()

import redis_cache
redis_cache.init_cache()

import comparison_analysis
import hr_interview

# Shared runtime config (LLM/TTS/STT). With multiple workers, an admin edit only
# mutates one worker's RUNTIME_CONFIG dict. Postgres holds the durable, shared copy
# (so changes survive restarts and reach every worker); Redis caches it for fast reads.
_RUNTIME_CONFIG_KEY = "config:runtime"   # Redis key
_CONFIG_DB_KEY = "runtime"               # app_config.config_key


def _sync_runtime_config():
    """Refresh RUNTIME_CONFIG from the shared store so all workers agree.
    Redis first (fast); Postgres (durable) on miss, repopulating Redis. No-op if
    neither is available — the in-process dict stays the source of truth."""
    if redis_cache.is_available():
        cfg = redis_cache.get_json(_RUNTIME_CONFIG_KEY)
        if cfg:
            RUNTIME_CONFIG.update(cfg)
            return
    if database.is_available():
        cfg = database.get_app_config(_CONFIG_DB_KEY)
        if cfg:
            RUNTIME_CONFIG.update(cfg)
            if redis_cache.is_available():
                redis_cache.set_json(_RUNTIME_CONFIG_KEY, RUNTIME_CONFIG)


def _persist_runtime_config():
    """After an admin change: write Postgres (durable) and refresh the Redis cache,
    so the new config survives restarts and reaches the other workers."""
    if database.is_available():
        database.save_app_config(_CONFIG_DB_KEY, RUNTIME_CONFIG)
    if redis_cache.is_available():
        redis_cache.set_json(_RUNTIME_CONFIG_KEY, RUNTIME_CONFIG)


# Adopt persisted config at boot so an admin's earlier changes survive restarts;
# seed defaults on first run. Postgres is the source of truth, so only refresh
# Redis from it when we actually read/seeded the durable value. If Postgres is
# unavailable at this boot (e.g. a transient connection failure during a
# max-requests worker recycle), never overwrite the shared Redis value with this
# worker's hardcoded defaults — that would silently revert an admin's model
# choice for every worker. Seed Redis only when the key is absent.
_seeded_from_db = False
if database.is_available():
    _persisted_cfg = database.get_app_config(_CONFIG_DB_KEY)
    if _persisted_cfg:
        RUNTIME_CONFIG.update(_persisted_cfg)
    else:
        database.save_app_config(_CONFIG_DB_KEY, RUNTIME_CONFIG)
    _seeded_from_db = True
if redis_cache.is_available():
    if _seeded_from_db:
        redis_cache.set_json(_RUNTIME_CONFIG_KEY, RUNTIME_CONFIG)
    elif redis_cache.get_json(_RUNTIME_CONFIG_KEY) is None:
        redis_cache.set_json(_RUNTIME_CONFIG_KEY, RUNTIME_CONFIG)


class DatabaseSessions:
    def __init__(self):
        self._memory = {}

    def __contains__(self, key):
        if database.is_available():
            if redis_cache.get_session(key) is not None:
                return True
            return database.active_session_exists(key)
        return key in self._memory

    def __getitem__(self, key):
        if database.is_available():
            cached = redis_cache.get_session(key)
            if cached is not None:
                return cached
            val = database.get_active_session(key)
            if val is None:
                raise KeyError(key)
            redis_cache.set_session(key, val)  # populate on miss
            return val
        return self._memory[key]

    def __setitem__(self, key, value):
        if database.is_available():
            # Postgres is the source of truth; write it first, then refresh the cache.
            database.save_active_session(key, value)
            redis_cache.set_session(key, value)
        else:
            self._memory[key] = value

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def setdefault(self, key, default):
        if key not in self:
            self[key] = default
            return default
        return self[key]

    def keys(self):
        if database.is_available():
            return database.list_active_session_keys()
        return self._memory.keys()

    def values(self):
        if database.is_available():
            return database.list_active_sessions()
        return list(self._memory.values())

    def items(self):
        if database.is_available():
            return [(s["id"], s) for s in database.list_active_sessions()]
        return list(self._memory.items())

    def __delitem__(self, key):
        if database.is_available():
            database.delete_active_session(key)
            redis_cache.delete_session(key)
        else:
            self._memory.pop(key, None)

sessions = DatabaseSessions()

# ── Candidate History (file-backed, keyed by email) ──────────────────────
HISTORY_FILE = os.path.join(os.path.dirname(__file__), "candidate_history.json")

def _load_history() -> dict:
    try:
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, "r") as f:
                return json.load(f)
    except: pass
    return {}

def _save_history_to_disk():
    try:
        with open(HISTORY_FILE, "w") as f:
            json.dump(candidate_history, f, indent=2, default=str)
    except Exception as e:
        log.error(f"[History] Save failed: {e}")

# Only load the whole-file snapshot in the no-DB fallback. When the DB is the source of
# truth, returning-candidate history is fetched per-email on demand via get_candidate_previous,
# so loading every candidate into each worker at startup would be wasted RAM and stale.
candidate_history: dict[str, list[dict]] = {} if database.is_available() else _load_history()
if not database.is_available():
    log.info(f"[History] Loaded {sum(len(v) for v in candidate_history.values())} sessions for {len(candidate_history)} candidates")


# Design Verification topics
_DV_TOPIC_KEYWORDS = {
    "covergroup": "Functional Coverage",
    "coverage": "Functional Coverage",
    "mailbox": "Communication",
    "queue": "Data Structures",
    "scoreboard": "Verification Components",
    "interface": "Interfaces",
    "constraint": "Constrained Random",
    "random": "Constrained Random",
    "sequence": "UVM Sequences",
    "sequencer": "UVM Sequencer",
    "uvm": "UVM Framework",
    "assertion": "Assertions",
    "sva": "SystemVerilog Assertions",
    "clock domain": "Clock Domain Crossing",
    "cdc": "Clock Domain Crossing",
    "phase": "UVM Phases",
    "testbench": "Testbench Architecture",
    "fifo": "FIFO Design",
    "alu": "ALU Design",
}

# Physical Design topics
_PD_TOPIC_KEYWORDS = {
    "floorplan": "Floorplanning",
    "placement": "Placement",
    "cts": "Clock Tree Synthesis",
    "clock tree": "Clock Tree Synthesis",
    "routing": "Routing",
    "sta": "Static Timing Analysis",
    "timing": "Timing Analysis",
    "setup": "Timing Constraints",
    "hold": "Timing Constraints",
    "power": "Power Optimization",
    "ir drop": "IR Drop",
    "lvs": "LVS Checking",
    "drc": "DRC Rules",
}

# Analog topics
_ANALOG_TOPIC_KEYWORDS = {
    "opamp": "Opamp Design",
    "comparator": "Comparator Design",
    "bandgap": "Bandgap Reference",
    "pll": "PLL Design",
    "adc": "ADC Design",
    "dac": "DAC Design",
}

_ALL_TOPIC_KEYWORDS = {**_DV_TOPIC_KEYWORDS, **_PD_TOPIC_KEYWORDS, **_ANALOG_TOPIC_KEYWORDS}
_ALL_TOPIC_LABELS = sorted(set(_ALL_TOPIC_KEYWORDS.values()))


def _extract_topic_from_question(question: str) -> str:
    """Extract topic from question text using keyword matching.
    Fallback for when the LLM classifier (_classify_topic_dynamic) is
    unavailable -- prone to false matches on substrings (e.g. "clock"
    inside "clock domain crossing"), which is why it's not the primary path."""
    if not question:
        return ""
    q = question.lower()
    for keyword, topic in _ALL_TOPIC_KEYWORDS.items():
        if keyword in q:
            return topic
    return "General"


def _classify_topic_dynamic(question: str) -> str:
    """Classify a question's VLSI/DV/analog topic with gpt-5-nano, constrained
    to the app's existing topic taxonomy so labels stay consistent with the
    per-topic breakdown the eval LLM already produces. Falls back to keyword
    matching only if the API call fails."""
    if not question:
        return ""
    try:
        topic_list = ", ".join(_ALL_TOPIC_LABELS)
        _tc_t0 = time.time()
        text, _tc_usage = call_llm(
            [
                {
                    "role": "system",
                    "content": (
                        "Classify the following VLSI/chip-design interview question into "
                        "exactly one topic from this list: " + topic_list + ", General. "
                        "Reply with ONLY the topic label, nothing else."
                    ),
                },
                {"role": "user", "content": question},
            ],
            model_id="gpt-5-nano",
            max_tokens=20,
        )
        _tc_ms = round((time.time() - _tc_t0) * 1000)
        threading.Thread(target=database.log_llm_call, args=(
            "", "LLM_topic_classify", "gpt-5-nano",
            _tc_usage.get("input_tokens", 0), _tc_usage.get("output_tokens", 0),
            _tc_ms, _tc_usage.get("cost_usd", 0.0)), daemon=True).start()
        label = text.strip().strip('"').strip(".")
        return label if label else _extract_topic_from_question(question)
    except Exception as e:
        log.warning(f"[Topic Classify] gpt-5-nano call failed, falling back to keyword match: {e}")
        return _extract_topic_from_question(question)


def save_candidate_session(session):
    """Save completed session to candidate history and generate comparison if applicable."""
    email = session.get("resume", {}).get("email", "")
    if not email:
        return

    # Extract topics from questions
    topics_asked = []
    for entry in session.get("conversation", []):
        if entry.get("question"):
            topic = _extract_topic_from_question(entry.get("question", ""))
            topics_asked.append(topic)

    summary = {
        "session_id": session["id"],
        "date": datetime.now(tz=timezone.utc).isoformat(),
        "domain": session.get("resume", {}).get("domain", ""),
        "mode": session.get("mode", "mock"),   # "hr" = HR interview: own limit and question memory
        "turns": session.get("turn", 0),
        "answered": _count_answered(session),
        "topics_asked": topics_asked,
        "questions_asked": [e.get("question", "") for e in session.get("conversation", []) if e.get("question")],
        # specific concept of each question (tag classifier), for cross-interview topic memory
        "concepts_asked": list(dict.fromkeys(c for c in (e.get("concept") for e in session.get("conversation", [])) if c)),
        # curriculum sub-topics covered (tagger labels; the targets given if none were tagged)
        "subtopics_asked": list(dict.fromkeys(s for s in (e.get("subtopic") for e in session.get("conversation", [])) if s))
                           or list(session.get("subtopic_targets", [])),
        "projects": session.get("resume", {}).get("key_projects", []),
        "skills": session.get("resume", {}).get("skills", []),
        "tools": session.get("resume", {}).get("tools", []),
        "weak_signals": [],
    }
    ev = session.get("evaluation")
    if ev:
        summary["evaluation"] = {
            "status": ev.get("status"),
            "overall_score": ev.get("overall_score"),
            "recommendation": ev.get("recommendation"),
            "level_fit": ev.get("level_fit"),
        }
    if database.is_available():
        database.save_candidate_history(email, session["id"], summary)
    else:
        candidate_history.setdefault(email, []).append(summary)
        _save_history_to_disk()
    log.info(f"[History] Saved for {email}: {summary['turns']} turns, session {summary['session_id'][:8]}")

    # Generate comparison analysis if this is not the first interview
    _generate_comparison_async(session, email)


def _generate_comparison_async(session, email):
    """Generate comparison analysis in background thread (non-blocking)."""
    def _worker():
        try:
            # Get previous sessions
            previous_sessions = get_candidate_previous(email, session.get("mode", "mock"))
            # Filter out current session
            previous_sessions = [s for s in previous_sessions if s.get("session_id") != session["id"]]

            if not previous_sessions:
                log.info(f"[Comparison] Skipping for {email} - first interview")
                return

            # Generate comparison
            comparison = comparison_analysis.compare_interviews(
                current_session=session,
                previous_sessions=previous_sessions,
                openai_client=openai_client,
                model="gpt-4o-mini"  # Use OpenAI model for comparison
            )

            # Store ONLY evaluation.comparison — writing the whole evaluation from this thread's
            # stale copy wiped a score that the evaluation thread had saved seconds earlier.
            if database.is_available():
                database.save_session_comparison(session["id"], comparison)
                redis_cache.delete_session(session["id"])
            else:
                session.setdefault("evaluation", {})["comparison"] = comparison

            log.info(f"[Comparison] Generated for session {session['id'][:8]}, candidate: {email}")

        except Exception as e:
            log.error(f"[Comparison] Failed to generate async comparison: {e}")

    threading.Thread(target=_worker, daemon=True).start()


def get_candidate_previous(email: str, mode: str = "mock") -> list[dict]:
    """Previous sessions of a returning candidate (oldest first). HR and technical interviews
    are kept apart: mode="hr" gives only HR interviews, anything else only technical ones."""
    history = database.get_candidate_history(email) if database.is_available() else candidate_history.get(email, [])
    return [ps for ps in history if hr_interview.is_hr(ps) == (mode == hr_interview.MODE)]


def _answered_previous(email: str, mode: str = "mock") -> list[dict]:
    """Earlier interviews that had at least one answer. 0-answer interviews (left at the
    greeting) are skipped for question memory and interview numbering — counting them
    pushed real interviews out of the memory window."""
    return [ps for ps in get_candidate_previous(email, mode)
            if (ps.get("answered", ps.get("turns", 0)) or 0) > 0]


PREV_QUESTIONS_MAX = 80   # how many questions from earlier interviews the interviewer is told to avoid

_SKIP_QUESTION_PREFIXES = ("good morning", "good afternoon", "good evening", "tell me about yourself",
                           "welcome back", "thanks for coming", "don't go personal", "let's focus",
                           "please answer in english", "take your time", "that covers what i needed",
                           "thank you for your time", "i'll decide what to ask", "let's continue",
                           "let's move on")


def _previous_questions(prev_sessions, current_session_id="") -> list[str]:
    """Real questions from ALL earlier interviews, newest first, de-duplicated, capped."""
    out, seen = [], set()
    for ps in reversed(prev_sessions):
        if ps.get("session_id") == current_session_id:
            continue
        for q in ps.get("questions_asked", []):
            ql = (q or "").strip().lower()
            if len(ql) < 15 or ql.startswith(_SKIP_QUESTION_PREFIXES) or ql in seen:
                continue
            seen.add(ql)
            out.append(q.strip())
            if len(out) >= PREV_QUESTIONS_MAX:
                return out
    return out


# ── Concept memory ───────────────────────────────────────────────────────
# Questions are worded differently from one interview to the next, so a question list
# alone let the same concept come back ("what is electromigration…" one day, "why is
# electromigration a concern…" the next). Each question is tagged with its specific
# concept (tag classifier) and the interviewer is told which concepts are covered.
CONCEPTS_MAX = 60
_concept_fill_running = set()
_concept_fill_lock = threading.Lock()


def _norm_concept(c) -> str:
    c = re.sub(r"\s+", " ", str(c or "")).strip().strip(".").lower()
    return c if 2 < len(c) <= 40 else ""


def _previous_concepts(prev_sessions, current_session_id="") -> list[str]:
    """Concepts from earlier interviews, newest first, de-duplicated, capped."""
    out = []
    for ps in reversed(prev_sessions):
        if ps.get("session_id") == current_session_id:
            continue
        for c in ps.get("concepts_asked") or []:
            c = _norm_concept(c)
            if c and c not in out:
                out.append(c)
                if len(out) >= CONCEPTS_MAX:
                    return out
    return out


def _concepts_block(session) -> str:
    """CONCEPTS ALREADY COVERED steering text (earlier interviews + this one), or ''."""
    earlier = session.get("_prev_concepts_cache") or []
    now = list(dict.fromkeys(c for c in (_norm_concept(e.get("concept"))
                                         for e in session.get("conversation", [])) if c))
    if not earlier and not now:
        return ""
    lines = []
    if now:
        lines.append("This interview: " + ", ".join(now))
    if earlier:
        lines.append("Earlier interviews: " + ", ".join(earlier))
    return ("\n\nCONCEPTS ALREADY COVERED — " + " | ".join(lines) + "\nFor a NEW topic, do NOT build the "
            "question around any of these concepts, even worded differently ('what is electromigration' "
            "and 'why is electromigration a concern' are the SAME concept). Pick a concept that is not in "
            "this list. A follow-up on the current answer is the only exception.")


def _fill_missing_concepts(email: str, current_session_id: str = ""):
    """One-time: tag the questions of earlier interviews saved before concept tagging
    existed, and store the result in their history row. Runs in a background thread at
    interview start, so it never delays a question."""
    key = email.strip().lower()
    with _concept_fill_lock:
        if key in _concept_fill_running:      # a start retry while the fill is still running
            return
        _concept_fill_running.add(key)
    def _ask_list(prompt):
        raw, _ = call_llm([{"role": "user", "content": prompt}],
                          model_id="gpt-4o-mini", temperature=0, max_tokens=600)
        parsed = safe_json(raw)
        if not isinstance(parsed, list):
            m = re.search(r"\[.*\]", raw or "", re.DOTALL)
            try:
                parsed = json.loads(m.group()) if m else None
            except ValueError:
                parsed = None
        return parsed if isinstance(parsed, list) else []

    try:
        for ps in _answered_previous(email):
            sid = ps.get("session_id")
            if not sid or sid == current_session_id:
                continue
            need_concepts = "concepts_asked" not in ps
            # Earlier interviews of a domain with a curriculum: map their questions to its sub-topics.
            ps_domain = ps.get("domain") or "physical_design"
            need_subtopics = (curriculum is not None and "subtopics_asked" not in ps
                              and ps_domain in curriculum.CURRICULA)
            if not (need_concepts or need_subtopics):
                continue
            qs = [q for q in ps.get("questions_asked", [])
                  if q and len(q) >= 15 and not q.strip().lower().startswith(_SKIP_QUESTION_PREFIXES)]
            numbered = "\n".join(f"{i + 1}. {q}" for i, q in enumerate(qs))
            if need_concepts:
                concepts = []
                if qs:
                    parsed = _ask_list(
                        "For each interview question below, give the specific technical concept it tests, "
                        "1-4 words, lowercase (e.g. 'electromigration', 'clock gating', 'setup vs hold', "
                        "'congestion debug'), not a broad area. Return ONLY a JSON list of strings, one per "
                        "question, same order.\n\n" + numbered)
                    concepts = list(dict.fromkeys(c for c in (_norm_concept(x) for x in parsed) if c))
                database.update_candidate_history_key(sid, "concepts_asked", concepts)
                log.info(f"[Concepts] filled {len(concepts)} concepts for earlier interview {sid[:8]} ({email})")
            if need_subtopics:
                subs = []
                if qs:
                    parsed = _ask_list(
                        "Map each interview question below to the closest sub-topic of this "
                        "curriculum. Return ONLY a JSON list of sub-topic NUMBERS, one per "
                        "question, same order.\n\nCURRICULUM:\n" + curriculum.numbered_subtopics(ps_domain)
                        + "\n\nQUESTIONS:\n" + numbered)
                    all_subs = curriculum.SUBTOPICS[ps_domain]
                    for x in parsed:
                        try:
                            n = int(x)
                        except (TypeError, ValueError):
                            continue
                        if 1 <= n <= len(all_subs):
                            subs.append(all_subs[n - 1])
                    subs = list(dict.fromkeys(subs))
                database.update_candidate_history_key(sid, "subtopics_asked", subs)
                log.info(f"[Curriculum] filled {len(subs)} sub-topics for earlier interview {sid[:8]} ({email})")
    except Exception as e:
        log.warning(f"[Concepts] fill failed for {email}: {e}")
    finally:
        with _concept_fill_lock:
            _concept_fill_running.discard(key)

# ── Auth ─────────────────────────────────────────────────────────────────
security = HTTPBearer(auto_error=False)

def create_token(sub: str, role: str = "admin"):
    return jwt.encode({"sub": sub, "role": role, "exp": datetime.now(tz=timezone.utc) + timedelta(hours=8)}, JWT_SECRET, algorithm="HS256")

async def require_admin(request: Request, credentials: HTTPAuthorizationCredentials = Depends(security)):
    api_key = request.headers.get("X-API-Key", "")
    if api_key and LMS_API_KEY and api_key == LMS_API_KEY:
        return {"sub": "lms", "role": "admin"}
    token = None
    if credentials:
        token = credentials.credentials
    else:
        token = request.cookies.get("auth_token")
    if not token:
        raise HTTPException(401, "Not authenticated")
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        return payload
    except JWTError:
        raise HTTPException(401, "Invalid token")

@app.post("/api/login")
async def login(data: dict):
    if data.get("username") == ADMIN_USER and data.get("password") == ADMIN_PASS:
        token = create_token(ADMIN_USER)
        return {"token": token, "user": ADMIN_USER}
    raise HTTPException(401, "Invalid credentials")

# ── Cost Tracking ────────────────────────────────────────────────────────

# Pricing per 1M tokens (input, output) — keep in sync with AVAILABLE_MODELS
_LLM_PRICING = {
    "gpt-4o-mini":                              (0.15, 0.60),
    "gpt-4o-mini-transcribe":                   (1.25, 5.00),
    "gpt-4.1-mini":                             (0.40, 1.60),
    "gpt-5-nano":                                (0.05, 0.40),
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (1.00, 5.00),
    "grok-4-1-fast-non-reasoning":              (0.20, 0.50),
    "us.meta.llama4-maverick-17b-instruct-v1:0":(0.17, 0.17),
    "us.meta.llama4-scout-17b-instruct-v1:0":   (0.17, 0.17),
    "us.amazon.nova-lite-v1:0":                 (0.06, 0.24),
    "us.amazon.nova-micro-v1:0":                (0.035, 0.14),
    "us.amazon.nova-pro-v1:0":                  (0.80, 3.20),
    "us.meta.llama3-3-70b-instruct-v1:0":       (0.72, 0.72),
    "us.anthropic.claude-sonnet-4-6":           (3.00, 15.00),
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0": (3.00, 15.00),
    "us.anthropic.claude-opus-4-6-v1":          (15.00, 75.00),
    "us.anthropic.claude-opus-4-5-20251101-v1:0": (15.00, 75.00),
    "us.deepseek.r1-v1:0":                     (1.35, 5.40),
    "grok-4-1-fast-reasoning":                  (0.20, 0.50),
    "us.mistral.pixtral-large-2502-v1:0":       (2.00, 6.00),
    "us.amazon.nova-premier-v1:0":              (2.50, 10.00),
}

# STT pricing per minute (fallback — OpenAI models use actual token-based cost from API response)
_STT_PRICING = {
    "gpt-4o-mini-transcribe": 0.003,
    "whisper-1": 0.006,
    "nova-3": 0.0059,
    "nova-2": 0.0043,
    "inworld/inworld-stt-1": 0.0025,  # $0.15/hr ≈ $0.0025/min
}

# TTS pricing per 1K characters (estimates)
_TTS_PRICING = {
    "deepgram": 0.015,
    "inworld": 0.015,  # $15/1M chars (TTS-1.5 Mini)
    "openai": 0.015,
    "kugel": 0.046,  # ~€0.043/min (Turbo) ≈ $0.046/1K chars at ~1000 chars/min English
}

# AWS Rekognition DetectFaces: $0.001/image (Group 1 API, first 1M images/month).
_REKOGNITION_COST_PER_IMAGE = 0.001


_tiktoken_enc = None
def _get_tiktoken():
    """Lazy-load tiktoken encoder (cl100k_base covers GPT-4o, GPT-4o-mini, GPT-4)."""
    global _tiktoken_enc
    if _tiktoken_enc is None:
        try:
            import tiktoken
            _tiktoken_enc = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _tiktoken_enc = False  # mark as unavailable
    return _tiktoken_enc if _tiktoken_enc else None


def _estimate_tokens(text: str, model: str = "") -> int:
    """Count tokens using tiktoken for OpenAI/Grok models, estimate for others.
    Claude ~3.5 chars/token, Llama ~3.8, OpenAI ~exact via tiktoken."""
    if not text:
        return 0
    enc = _get_tiktoken()
    # tiktoken is accurate for OpenAI and Grok (same tokenizer family)
    if enc and (not model or model.startswith("gpt-") or model.startswith("grok-")):
        return len(enc.encode(text))
    # Claude models: ~3.5 chars per token
    if model and ("anthropic" in model or "claude" in model):
        return max(1, int(len(text) / 3.5))
    # Llama/Meta models: ~3.8 chars per token
    if model and ("meta" in model or "llama" in model):
        return max(1, int(len(text) / 3.8))
    # tiktoken available but unknown model — still better than guessing
    if enc:
        return len(enc.encode(text))
    # Fallback: ~4 chars per token
    return max(1, len(text) // 4)


def _estimate_message_tokens(messages: list, model: str = "") -> int:
    """Estimate input tokens from a message list."""
    total = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            total += _estimate_tokens(content, model)
        elif isinstance(content, list):
            for block in content:
                total += _estimate_tokens(block.get("text", ""), model)
        total += 4  # role + formatting overhead
    return total


def _calc_llm_cost(model: str, input_tokens: int, output_tokens: int,
                   cache_read_tokens: int = 0, cache_creation_tokens: int = 0) -> float:
    """Calculate LLM cost in USD with prompt cache support.
    Cache reads: 0.1x for Bedrock Claude and gpt-5, 0.25x for gpt-4.1, 0.5x for gpt-4o.
    Cache writes are 25% more expensive (Bedrock Claude only; OpenAI has none)."""
    pricing = _LLM_PRICING.get(model, (0.15, 0.60))  # default to gpt-4o-mini
    in_price, out_price = pricing
    # NOTE: `input_tokens` is the UNCACHED input only — cache_read and cache_creation
    # are separate, additive counts (Bedrock reports it that way; call_llm / stream_llm
    # convert OpenAI's prompt_tokens, which include cached tokens, to the same form).
    # So do NOT subtract them from input_tokens. Bill each bucket at its own rate.
    cache_rate = 0.25 if model.startswith("gpt-4.1") else 0.5 if model.startswith("gpt-4o") else 0.1
    cost = (input_tokens * in_price
            + cache_read_tokens * in_price * cache_rate
            + cache_creation_tokens * in_price * 1.25
            + output_tokens * out_price) / 1_000_000
    return cost


def _get_audio_duration_ms(audio_bytes: bytes, ext: str = "webm") -> int:
    """Get audio duration in ms using ffprobe. Returns 0 if detection fails."""
    import subprocess
    tmp_path = tempfile.mktemp(suffix=f".{ext}")
    try:
        with open(tmp_path, "wb") as f:
            f.write(audio_bytes)
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", tmp_path],
            capture_output=True, text=True, timeout=5,
        )
        return int(float(result.stdout.strip()) * 1000) if result.stdout.strip() else 0
    except Exception:
        return 0
    finally:
        try: os.remove(tmp_path)
        except: pass


def _calc_stt_cost(model: str, duration_ms: int) -> float:
    """Calculate STT cost in USD. duration_ms is actual audio length."""
    rate = _STT_PRICING.get(model, 0.006)
    minutes = duration_ms / 60000
    return minutes * rate


def _calc_tts_cost(provider: str, chars: int) -> float:
    """Calculate TTS cost in USD."""
    rate = _TTS_PRICING.get(provider, 0.015)
    return (chars / 1000) * rate


def _obs_entry(step: str, model: str, latency_ms: int, status: str = "success",
               input_tokens: int = 0, output_tokens: int = 0, chars: int = 0,
               cost_usd: float = 0.0, error: str = "", **extra) -> dict:
    """Build a standardized obs_log entry."""
    entry = {
        "step": step,
        "model": model,
        "latency_ms": latency_ms,
        "status": status,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "chars": chars,
        "cost_usd": round(cost_usd, 6),
        "ts": time.time(),
    }
    if error:
        entry["error"] = error
    entry.update(extra)
    return entry


# ── Interview Duration Tracking ──────────────────────────────────────────

# Shown to the student when the interview stops, and exposed to the LMS as end_message.
END_MESSAGES = {
    "manual": "The interview was ended by the student.",
    "time_limit": "The interview ended because the time limit was reached.",
    "completed": "The interview was completed.",
    "llm_decision": "The interviewer completed the interview.",
    "stop_agent": "The interviewer completed the interview.",
    "hard_max": "The interview ended because the maximum length was reached.",
    "stale_timeout": "The interview was closed automatically after a long period of inactivity.",
    "abusive_behavior": "The interview was ended because of inappropriate language.",
    "domain_mismatch": "The interview was not conducted: the student's background does not match this interview's role.",
    "speaker_verification_failed": "The interview was ended: a different speaker's voice was detected.",
    "voice_mismatch": "The interview was ended: a different speaker's voice was detected.",
    "face_mismatch": "The interview was ended: a different person was detected on camera.",
    "no_face_detected": "The interview was ended: no face was visible on camera.",
    "camera_off": "The interview was ended because the camera was turned off.",
    "camera_covered": "The interview was ended because the camera was covered.",
    "user_not_in_front": "The interview was ended because the student left the camera view.",
    "multiple_persons": "The interview was ended because more than one person was detected on camera.",
    "phone_detected": "The interview was ended because a phone was detected on camera.",
    "eye_away": "The interview was ended because the student repeatedly looked away from the screen.",
    "tab_switch": "The interview was ended because the student switched tabs or windows.",
    "window_resize": "The interview was ended because the browser window was resized.",
    "screen_overlay": "The interview was ended because a screen overlay was detected.",
    "ai_tool_detected": "The interview was ended because an AI tool was detected.",
    "ai_answer_detected": "The interview was ended because an answer was flagged as AI-generated.",
}

def _end_interview(session, reason="manual"):
    """Mark interview as ended and track duration with reason.

    Args:
        session: Interview session dict
        reason: One of: time_limit, domain_mismatch, abusive_behavior, llm_decision,
                stop_agent, hard_max, speaker_verification_failed, camera_off, manual
    """
    session["phase"] = "ended"
    session["ended_at"] = time.time()
    session["end_reason"] = reason
    session["end_message"] = END_MESSAGES.get(reason, "The interview has ended.")
    started = session.get("started_at", session["ended_at"])
    duration_minutes = round((session["ended_at"] - started) / 60, 2)
    session["duration_minutes"] = duration_minutes
    sid = session.get("id", "unknown")[:8]
    log.info(f"[Interview] Session {sid} ended - Reason: {reason} | Duration: {duration_minutes} min ({session['turn']} turns)")



# ── LLM Routing ──────────────────────────────────────────────────────────

def call_llm(messages, model_id="", temperature=0.5, max_tokens=500,
             _step="", _session_id=""):
    """Route to correct LLM: OpenAI, Bedrock, or Grok.
    Returns (text, usage_dict) where usage_dict has input_tokens, output_tokens, cost_usd."""
    model = model_id or RUNTIME_CONFIG["qgen_model"]
    input_est = _estimate_message_tokens(messages, model)
    _t0 = time.time()

    # Grok
    if model.startswith("grok-") and xai_client:
        import httpx
        resp = xai_client.chat.completions.create(
            model=model, messages=messages,
            temperature=temperature, max_tokens=max_tokens,
            timeout=httpx.Timeout(15.0),
        )
        text = resp.choices[0].message.content.strip()
        in_tok = getattr(resp.usage, "prompt_tokens", input_est) if resp.usage else input_est
        out_tok = getattr(resp.usage, "completion_tokens", _estimate_tokens(text, model)) if resp.usage else _estimate_tokens(text, model)
        return text, {"input_tokens": in_tok, "output_tokens": out_tok, "cost_usd": _calc_llm_cost(model, in_tok, out_tok)}

    # Bedrock (Claude, Llama, Nova, etc.)
    if bedrock_client and (model.startswith("us.") or "anthropic" in model or "amazon" in model or "meta" in model):
        text, usage = _call_bedrock(messages, model, temperature, max_tokens)
        in_tok = usage.get("input_tokens") or input_est
        out_tok = usage.get("output_tokens") or _estimate_tokens(text, model)
        cr = usage.get("cache_read_input_tokens", 0)
        cc = usage.get("cache_creation_input_tokens", 0)
        return text, {"input_tokens": in_tok, "output_tokens": out_tok,
                       "cache_read_input_tokens": cr, "cache_creation_input_tokens": cc,
                       "cost_usd": _calc_llm_cost(model, in_tok, out_tok, cr, cc)}

    # OpenAI (default)
    # gpt-5 family only supports default temperature, uses
    # max_completion_tokens instead of max_tokens, and -- being a reasoning
    # model -- burns the token budget on hidden reasoning tokens before any
    # visible output unless reasoning_effort is capped down.
    if model.startswith("gpt-5"):
        resp = openai_client.chat.completions.create(
            model=model, messages=messages,
            max_completion_tokens=max(max_tokens, 60),
            reasoning_effort="minimal",
        )
    else:
        resp = openai_client.chat.completions.create(
            model=model, messages=messages,
            temperature=temperature, max_tokens=max_tokens,
        )
    text = resp.choices[0].message.content.strip()
    if resp.usage:
        return text, _openai_usage(model, resp.usage)
    in_tok, out_tok = input_est, _estimate_tokens(text, model)
    return text, {"input_tokens": in_tok, "output_tokens": out_tok, "cost_usd": _calc_llm_cost(model, in_tok, out_tok)}


def _openai_usage(model: str, u) -> dict:
    """OpenAI usage → our usage dict. prompt_tokens include the cached tokens; split them so
    input_tokens is the uncached part and cached tokens get the cache rate."""
    cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0
    in_tok = max(0, (u.prompt_tokens or 0) - cached)
    out_tok = u.completion_tokens or 0
    return {"input_tokens": in_tok, "output_tokens": out_tok, "cache_read_input_tokens": cached,
            "cost_usd": _calc_llm_cost(model, in_tok, out_tok, cached)}


def stream_llm(messages, model_id="", temperature=0.5, max_tokens=500, usage_out=None):
    """Stream LLM tokens. Yields text chunks. Works with OpenAI and Grok.
    usage_out (dict): filled with the real token usage when the stream ends (OpenAI, Bedrock)."""
    import httpx
    model = model_id or RUNTIME_CONFIG["qgen_model"]

    # Grok streaming
    if model.startswith("grok-") and xai_client:
        try:
            stream = xai_client.chat.completions.create(
                model=model, messages=messages,
                temperature=temperature, max_tokens=max_tokens,
                stream=True, timeout=httpx.Timeout(20.0),
            )
            for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content
        except Exception as e:
            log.error(f"[StreamLLM] Grok streaming error: {e}")
        return

    # Bedrock streaming (Claude, Llama, Nova, etc.)
    if bedrock_client and (model.startswith("us.") or "anthropic" in model or "amazon" in model or "meta" in model):
        try:
            for chunk in _stream_bedrock(messages, model, temperature, max_tokens):
                yield chunk
            if usage_out is not None:
                usage_out.update(_last_stream_bedrock_usage)
        except Exception as e:
            log.error(f"[StreamLLM] Bedrock streaming error: {e}")
        return

    # OpenAI streaming — include_usage adds a last chunk with the real token counts
    try:
        stream = openai_client.chat.completions.create(
            model=model, messages=messages,
            temperature=temperature, max_tokens=max_tokens,
            stream=True, timeout=httpx.Timeout(20.0),
            stream_options={"include_usage": True},
        )
        for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content
            if getattr(chunk, "usage", None) and usage_out is not None:
                usage_out.update(_openai_usage(model, chunk.usage))
    except Exception as e:
        log.error(f"[StreamLLM] OpenAI streaming error: {e}")


def _pcm_to_wav(pcm_bytes: bytes, sample_rate: int = 24000) -> bytes:
    """Wrap raw PCM s16le bytes in a WAV header. Kugel returns raw PCM, but the
    browser <audio> element and the rest of the pipeline expect a container."""
    import struct
    data_size = len(pcm_bytes)
    byte_rate = sample_rate * 2  # mono, 16-bit
    header = b"RIFF" + struct.pack("<I", 36 + data_size) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, byte_rate, 2, 16)
    header += b"data" + struct.pack("<I", data_size)
    return header + pcm_bytes


def _kugel_tts(text: str, voice: str) -> bytes:
    """Call Kugel TTS and return playable WAV bytes (PCM wrapped). Returns b'' on failure."""
    if not KUGEL_API_KEY or not text.strip():
        return b""
    try:
        voice_id = int(voice) if voice and str(voice).isdigit() else None
    except (TypeError, ValueError):
        voice_id = None
    body = {"text": text[:10000], "model_id": KUGEL_MODEL_ID, "sample_rate": KUGEL_SAMPLE_RATE}
    if voice_id is not None:
        body["voice_id"] = voice_id
    try:
        r = http_requests.post(
            "https://api.kugelaudio.com/v1/tts/generate",
            headers={"Authorization": f"Bearer {KUGEL_API_KEY}",
                     "Content-Type": "application/json; charset=utf-8"},
            json=body, timeout=15,
        )
        r.raise_for_status()
        sr = int(r.headers.get("X-Sample-Rate", KUGEL_SAMPLE_RATE))
        return _pcm_to_wav(r.content, sample_rate=sr)
    except Exception as e:
        log.error(f"[TTS] Kugel error: {e}")
        return b""


def tts_chunk(text: str) -> bytes:
    """Generate TTS audio bytes for a text chunk. Returns raw audio bytes."""
    if not RUNTIME_CONFIG.get("tts_enabled", True) or not text.strip():
        return b""
    # Underscores are kept in the UI (e.g. set_false_path) but read oddly aloud,
    # so replace them with spaces for TTS only.
    text = text.replace("_", " ")
    provider = RUNTIME_CONFIG.get("tts_provider", "deepgram")
    voice = RUNTIME_CONFIG.get("tts_voice", "aura-asteria-en")

    if provider == "deepgram" and DEEPGRAM_API_KEY:
        try:
            r = http_requests.post(f"https://api.deepgram.com/v1/speak?model={voice}",
                headers={"Authorization": f"Token {DEEPGRAM_API_KEY}", "Content-Type": "application/json"},
                json={"text": text[:2000]}, timeout=15)
            r.raise_for_status()
            return r.content
        except Exception as e:
            log.error(f"[TTS Stream] Deepgram error: {e}")

    if provider == "kugel" and KUGEL_API_KEY:
        wav = _kugel_tts(text[:2000], voice)
        if wav:
            return wav

    if provider == "inworld" and INWORLD_API_KEY:
        iw_body = {"text": text[:2000], "voiceId": voice or INWORLD_VOICE_ID, "modelId": INWORLD_MODEL_ID}
        if "sia" in (voice or "").lower():
            iw_body["audioConfig"] = {"speakingRate": 1.25}
        try:
            r = http_requests.post("https://api.inworld.ai/tts/v1/voice:stream",
                headers={"Authorization": f"Basic {INWORLD_API_KEY}", "Content-Type": "application/json"},
                json=iw_body, timeout=15, stream=True)
            r.raise_for_status()
            audio_parts = []
            for line in r.iter_lines():
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                    ac = chunk.get("result", chunk).get("audioContent")
                    if ac:
                        audio_parts.append(base64.b64decode(ac))
                except (json.JSONDecodeError, KeyError):
                    pass
            if audio_parts:
                return b"".join(audio_parts)
        except Exception as e:
            log.error(f"[TTS Stream] Inworld stream error: {e}")
        try:
            r = http_requests.post("https://api.inworld.ai/tts/v1/voice",
                headers={"Authorization": f"Basic {INWORLD_API_KEY}", "Content-Type": "application/json"},
                json=iw_body, timeout=15)
            r.raise_for_status()
            data = r.json() if "json" in r.headers.get("content-type", "") else None
            if data and data.get("audioContent"):
                return base64.b64decode(data["audioContent"])
            return r.content
        except Exception as e:
            log.error(f"[TTS Stream] Inworld error: {e}")

    _OPENAI_VOICES = {"nova", "shimmer", "echo", "onyx", "fable", "alloy", "ash", "sage", "coral"}
    if OPENAI_API_KEY:
        try:
            oai_voice = voice if voice in _OPENAI_VOICES else "nova"
            response = openai_client.audio.speech.create(model="tts-1", voice=oai_voice, input=text[:2000])
            return response.content
        except Exception as e:
            log.error(f"[TTS Stream] OpenAI error: {e}")

    return b""


def _build_bedrock_body(messages, model_id, temperature, max_tokens):
    """Build the request body for a Bedrock model. Returns (body_dict, model_type)
    where model_type is 'claude', 'llama', 'nova', or 'other'."""
    is_claude = "anthropic" in model_id.lower()
    system_text, user_text = "", ""
    for msg in messages:
        if msg["role"] == "system": system_text += msg["content"] + "\n"
        elif msg["role"] == "user": user_text += msg["content"] + "\n"
        elif msg["role"] == "assistant": pass

    if is_claude:
        top_system = ""
        filtered = []
        for msg in messages:
            if msg["role"] == "system":
                if not top_system and not filtered:
                    top_system += msg["content"] + "\n"
                else:
                    filtered.append({"role": "user", "content": msg["content"]})
            else:
                filtered.append(msg)
        if not filtered:
            filtered = [{"role": "user", "content": top_system.strip()}]
            top_system = ""
        merged = []
        for m in filtered:
            if merged and merged[-1]["role"] == m["role"]:
                prev_content = merged[-1]["content"] if isinstance(merged[-1]["content"], str) else merged[-1]["content"]
                new_content = m["content"] if isinstance(m["content"], str) else m["content"]
                merged[-1] = {"role": m["role"], "content": (prev_content if isinstance(prev_content, str) else prev_content) + "\n" + (new_content if isinstance(new_content, str) else new_content)}
            else:
                merged.append(m)
        for i, m in enumerate(merged):
            if isinstance(m.get("content"), str):
                merged[i] = {"role": m["role"], "content": [{"type": "text", "text": m["content"]}]}
        # Prompt caching: cache ONLY the stable system block (set below). We do NOT
        # put a breakpoint on the last user turn: the conversation history grows and
        # the volatile per-turn steering (asked-ledger / project coverage) is merged
        # into that turn, so it differs every request — caching it just writes a fresh
        # cache each turn that the next turn can never read (all writes, no reads).
        # The system block, by contrast, is byte-identical for the whole session, so a
        # single cache_control there gives a read hit on every turn after the first.
        body = {"anthropic_version": "bedrock-2023-05-31", "max_tokens": max_tokens, "temperature": temperature, "messages": merged}
        if top_system.strip():
            body["system"] = [{"type": "text", "text": top_system.strip(), "cache_control": {"type": "ephemeral"}}]
        return body, "claude"

    is_llama = "meta" in model_id.lower() or "llama" in model_id.lower()
    is_nova = "amazon" in model_id.lower() or "nova" in model_id.lower()
    if is_llama:
        prompt = ""
        if system_text: prompt += f"<|begin_of_text|><|start_header_id|>system<|end_header_id|>\n\n{system_text.strip()}<|eot_id|>"
        prompt += f"<|start_header_id|>user<|end_header_id|>\n\n{user_text.strip()}<|eot_id|><|start_header_id|>assistant<|end_header_id|>\n\n"
        return {"prompt": prompt, "max_gen_len": max_tokens, "temperature": temperature}, "llama"
    elif is_nova:
        body = {"inferenceConfig": {"maxTokens": max_tokens, "temperature": temperature}, "messages": [{"role": "user", "content": [{"text": user_text.strip()}]}]}
        if system_text.strip(): body["system"] = [{"text": system_text.strip()}]
        return body, "nova"
    else:
        return {"max_tokens": max_tokens, "temperature": temperature, "messages": messages}, "other"


def _parse_bedrock_response(result_body, model_type):
    """Extract text from a non-streaming Bedrock response."""
    if model_type == "claude": return result_body["content"][0]["text"].strip()
    elif model_type == "llama": return result_body.get("generation", "").strip()
    elif model_type == "nova": return result_body.get("output", {}).get("message", {}).get("content", [{}])[0].get("text", "").strip()
    elif "content" in result_body: return result_body["content"][0]["text"].strip()
    elif "choices" in result_body: return result_body["choices"][0].get("message", {}).get("content", result_body["choices"][0].get("text", "")).strip()
    return json.dumps(result_body)


def _call_bedrock(messages, model_id, temperature, max_tokens):
    """Call AWS Bedrock models (non-streaming). Returns (text, usage_dict)."""
    body, model_type = _build_bedrock_body(messages, model_id, temperature, max_tokens)
    resp = bedrock_client.invoke_model(modelId=model_id, contentType="application/json", accept="application/json", body=json.dumps(body))
    result_body = json.loads(resp["body"].read())
    text = _parse_bedrock_response(result_body, model_type)
    usage = result_body.get("usage", {})
    return text, {
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
    }


_last_stream_bedrock_usage = {}

def _stream_bedrock(messages, model_id, temperature, max_tokens):
    """Stream tokens from AWS Bedrock. Yields text chunks.
    Supports Claude (content_block_delta), Nova (contentBlockDelta),
    and Llama (generation token). Falls back to non-streaming for unknown models.
    After iteration, usage is available in _last_stream_bedrock_usage."""
    global _last_stream_bedrock_usage
    _last_stream_bedrock_usage = {}
    body, model_type = _build_bedrock_body(messages, model_id, temperature, max_tokens)

    try:
        resp = bedrock_client.invoke_model_with_response_stream(
            modelId=model_id, contentType="application/json", accept="application/json",
            body=json.dumps(body))
        stream = resp.get("body")
        if not stream:
            full, usage = _call_bedrock(messages, model_id, temperature, max_tokens)
            _last_stream_bedrock_usage = usage
            yield full
            return

        for event in stream:
            chunk = event.get("chunk")
            if not chunk:
                continue
            payload = json.loads(chunk["bytes"])

            if model_type == "claude":
                if payload.get("type") == "content_block_delta":
                    text = payload.get("delta", {}).get("text", "")
                    if text:
                        yield text
                elif payload.get("type") == "message_delta":
                    usage = payload.get("usage", {})
                    _last_stream_bedrock_usage["output_tokens"] = usage.get("output_tokens", 0)
                elif payload.get("type") == "message_start":
                    usage = payload.get("message", {}).get("usage", {})
                    _last_stream_bedrock_usage.update({
                        "input_tokens": usage.get("input_tokens", 0),
                        "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
                        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
                    })
            elif model_type == "nova":
                delta = payload.get("contentBlockDelta", {}).get("delta", {})
                text = delta.get("text", "")
                if text:
                    yield text
            elif model_type == "llama":
                text = payload.get("generation", "")
                if text:
                    yield text
            else:
                text = (payload.get("delta", {}).get("text", "") or
                        payload.get("generation", "") or
                        payload.get("outputText", ""))
                if text:
                    yield text

    except Exception as e:
        log.error(f"[Bedrock Stream] Streaming failed ({e}), falling back to non-streaming")
        full, usage = _call_bedrock(messages, model_id, temperature, max_tokens)
        _last_stream_bedrock_usage = usage
        yield full


# ── Cerebras (fast, free — for resume parsing) ──────────────────────────

def call_cerebras(messages, temperature=0.5, max_tokens=1000):
    """Fast resume parsing via Cerebras. Falls back to OpenAI."""
    if cerebras_client:
        try:
            resp = cerebras_client.chat.completions.create(
                model="llama3.1-8b", messages=messages,
                temperature=temperature, max_tokens=max_tokens,
            )
            return resp.choices[0].message.content.strip()
        except Exception as e:
            log.error(f"[Cerebras] Failed, falling back: {e}")
    text, _usage = call_llm(messages, temperature=temperature, max_tokens=max_tokens)
    return text


def safe_json(text: str):
    """Extract JSON from LLM response."""
    text = re.sub(r"```json|```", "", text).strip()
    try: return json.loads(text)
    except: pass
    m = re.search(r'\{.*\}', text, re.DOTALL)
    if m:
        try: return json.loads(m.group())
        except: pass
    return None


def _is_repeat_request(text: str) -> bool:
    """True if the candidate is asking to repeat the question.
    These should NOT be stored as answers — we should repeat the question."""
    if not text:
        return False
    t = text.strip().lower().strip("\"'").rstrip(".!?,").strip()
    if not t:
        return False

    # Common phrases asking to repeat
    _REPEAT_PHRASES = {
        "repeat", "repeat the question", "repeat question", "repeat that",
        "say again", "say that again", "can you repeat", "could you repeat",
        "please repeat", "pardon", "sorry", "what", "excuse me",
        "didn't understand", "didnt understand", "didn't get that", "didnt get that",
        "can you say that again", "could you say that again",
        "i didn't understand", "i didnt understand",
        "i didn't get that", "i didnt get that",
        "what was the question", "what is the question",
        "come again", "huh", "eh"
    }

    if t in _REPEAT_PHRASES:
        return True

    # Partial matches for flexibility
    if any(phrase in t for phrase in ["repeat", "say again", "didn't understand", "didnt understand", "pardon"]):
        if len(t) < 50:  # Short utterances only
            return True

    # Short replies (fallback when the LLM reply check is unavailable): "tell me again",
    # "explain it again", "once more", "I did not get the question", "come again"
    if len(t.split()) <= 12 and re.search(
            r"\b((say|tell|explain|ask|read)\s+(me\s+|it\s+|that\s+|the\s+question\s+)?again|"
            r"once\s+more|one\s+more\s+time|come\s+again|"
            r"(did\s*not|didn'?t|didnt)\s+(get|catch|hear|follow|understand)\s+(the\s+question|that|it|you)|"
            r"(did\s*not|didn'?t|didnt)\s+(get|catch|hear|follow|understand)$)", t):
        return True

    return False


_DONT_KNOW_RE = re.compile(
    r"\b(i\s*(do\s*not|don'?t|dont)\s*know|no\s*idea|(i'?m|i\s*am)\s*not\s*sure|not\s*sure|"
    r"(i\s*)?(do\s*not|don'?t|dont)\s*(remember|recall)|(i\s*)?(have\s*not|haven'?t)\s*(learned|studied|done)|"
    r"(i\s*)?(can'?t|cannot)\s*(answer|recall|remember)|(i'?m|i\s*am)\s*not\s*aware|skip(\s*this)?|"
    # asking to move on: "Can you move on to the next question?", "Ask me next question"
    r"move\s*on|move\s*to\s*(the\s*)?next|next\s*question|go\s*(on\s*)?(to\s*)?(the\s*)?next\s*(one|question))\b",
    re.I)


def _is_dont_know(answer: str) -> bool:
    """True for an honest "I don't know" answer ("I don't know the answer", "No idea, sir",
    "I'm not sure about that one"): a don't-know phrase in a SHORT answer. A longer attempt
    ("I'm not sure, but I think skew is …") is a real answer and keeps the follow-up logic."""
    a = (answer or "").strip()
    return bool(a) and len(a.split()) <= 12 and (bool(_DONT_KNOW_RE.search(a))
                                                 or bool(re.fullmatch(r"\W*pass\W*", a, re.I)))


REPLY_CHECK_MAX_WORDS = 25      # longer replies are always real answers (no LLM call, no delay)
REPLY_CHECK_TIMEOUT_SEC = 3.0   # past this, fall back to the phrase rules
_REPLY_KINDS = ("ANSWER", "REPEAT", "DONT_KNOW", "WAIT")
_REPLY_SYSTEM = (
    "You classify a candidate's spoken reply to an interview question. The reply comes from "
    "speech-to-text and may be garbled. Return ONLY JSON: {\"kind\": \"ANSWER|REPEAT|DONT_KNOW|WAIT\"}\n"
    "- ANSWER: any attempt to answer, even partial, wrong, vague or hedged (\"I'm not sure, but I "
    "think ...\"), or any reply with technical content.\n"
    "- REPEAT: asks to hear the question again, or says they didn't hear/understand/get the "
    "question (\"can you repeat\", \"I did not get the question\", \"explain the question again\", "
    "\"what do you mean\").\n"
    "- DONT_KNOW: says they don't know or can't answer, or asks to skip / move to the next "
    "question, with no real attempt at the answer.\n"
    "- WAIT: asks for a moment before answering (\"wait a second\", \"let me think\", \"give me a "
    "minute\") without answering yet.\n"
    "If the reply contains a real attempt at the answer, it is ANSWER.")


def _reply_rules(answer: str) -> str:
    """Phrase-rule fallback when the LLM check is unavailable."""
    if _is_repeat_request(answer):
        return "REPEAT"
    if _is_dont_know(answer):
        return "DONT_KNOW"
    return "ANSWER"


def classify_reply(question: str, answer: str, sid: str = "", session: dict | None = None) -> str:
    """What kind of reply this is: ANSWER, REPEAT (ask the same question again), DONT_KNOW
    (no follow-up, move to a new topic), WAIT (give them a moment, same question) or UNCLEAR
    (speech-to-text came back in a non-English script: ask them to say the answer again).
    Only short replies go to the LLM (RUNTIME_CONFIG reply_model, default gpt-4.1-mini); a
    long reply is an answer. Falls back to the phrase rules on error or timeout."""
    a = (answer or "").strip()
    if a and hr_interview.is_hr(session) and hr_interview.on_closing_question(session):
        return "ANSWER"   # any reply to the closing question ends the HR interview
    if a and _is_foreign_script(a):   # speech-to-text came back in another language
        log.info(f"[ReplyCheck] {sid[:8]} UNCLEAR (non-English script) | \"{a[:60]}\"")
        return "UNCLEAR"
    if not a or len(a.split()) > REPLY_CHECK_MAX_WORDS:
        return "ANSWER"
    box = {}

    def _run():
        try:
            model = RUNTIME_CONFIG.get("reply_model") or "gpt-4.1-mini"
            t0_r = time.time()
            raw, usage = call_llm([{"role": "system", "content": _REPLY_SYSTEM},
                                   {"role": "user", "content": f"QUESTION: {question}\nREPLY: {a}"}],
                                  model_id=model, temperature=0.0, max_tokens=20)
            box["kind"] = str((safe_json(raw) or {}).get("kind", "")).strip().upper()
            if session is not None:
                session.setdefault("obs_log", []).append(
                    _obs_entry("LLM_reply_check", model, round((time.time() - t0_r) * 1000),
                               input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
                               cost_usd=usage.get("cost_usd", 0.0),
                               cache_read_tokens=usage.get("cache_read_input_tokens", 0)))
        except Exception as e:
            box["error"] = str(e)

    t0 = time.time()
    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(REPLY_CHECK_TIMEOUT_SEC)
    kind = box.get("kind")
    ms = round((time.time() - t0) * 1000)
    if kind not in _REPLY_KINDS:
        kind = _reply_rules(a)
        log.info(f"[ReplyCheck] {sid[:8]} fallback to rules ({box.get('error') or 'timeout/bad output'}) "
                 f"→ {kind} | {ms}ms | \"{a[:60]}\"")
    else:
        log.info(f"[ReplyCheck] {sid[:8]} {kind} | {ms}ms | \"{a[:60]}\"")
    return kind


WAIT_REPLY = "Sure, take your time. Answer whenever you're ready."
UNCLEAR_REPLY = "Sorry, your voice wasn't clear. Could you please repeat your answer?"
UNCLEAR_MAX_RETRIES = 2   # per question; after that the reply is kept as the answer


def _is_foreign_script(text: str) -> bool:
    """True when a real share of the reply is in a non-Latin script (speech-to-text produced
    Chinese / Urdu / Telugu etc. from an English answer): at least 3 such letters, and either
    half of all letters or fewer than 8 English words besides. A real English answer with a few
    foreign words in it is kept, and so is one with a stray symbol (μ)."""
    letters = [ch for ch in (text or "") if ch.isalpha()]
    if not letters:
        return False
    foreign = sum(1 for ch in letters if not ("a" <= ch.lower() <= "z" or "À" <= ch <= "ɏ"))
    english_words = len(re.findall(r"\b[A-Za-z]{2,}\b", text))
    return foreign >= 3 and (foreign / len(letters) >= 0.5 or english_words < 8)


def _unclear_retry(session) -> bool:
    """Count one 'voice not clear' retry for the current question; False once the limit is
    reached (the reply is then kept as the answer, so the interview never loops)."""
    key = str(len(session.get("conversation") or []) - 1)
    counts = session.setdefault("_unclear_retries", {})
    if counts.get(key, 0) >= UNCLEAR_MAX_RETRIES:
        return False
    counts[key] = counts.get(key, 0) + 1
    return True


def _is_short_ack(segment: str) -> bool:
    """A short leading acknowledgement ("Okay.", "Got it.", "Let's switch tracks.") — no
    question in it, so it can be spoken before the repeat check on the question."""
    s = segment.strip()
    return bool(s) and "?" not in s and len(s.split()) <= 4


def _is_pause_prompt(text: str) -> bool:
    """True if the LLM output is a 'Take your time' / 'Go ahead' style pause prompt.
    These don't count as new questions — the candidate's next answer must attach
    to the ORIGINAL question, not to this prompt."""
    if not text:
        return False
    t = text.strip().lower().strip("\"'").rstrip(".!?,").strip()
    if not t:
        return False
    _PAUSE_EXACT = {
        "take your time", "please take your time", "ok take your time",
        "alright take your time", "sure take your time", "no rush",
        "take a moment", "please take a moment",
        "go ahead", "go ahead finish that thought",
        "go ahead complete your thought", "go ahead complete your thoughts",
        "please go ahead", "sure go ahead",
        "finish that thought", "complete your thought", "complete your thoughts",
        "go on", "please continue", "continue",
        "i'm listening", "im listening",
        "whenever you're ready", "whenever you are ready",
        "no worries take your time", "no worries",
    }
    if t in _PAUSE_EXACT:
        return True
    if len(t) > 80:
        return False
    _PAUSE_FRAGMENTS = ("take your time", "finish that thought", "complete your thought",
                        "complete your thoughts", "whenever you're ready",
                        "whenever you are ready", "i'm listening", "im listening")
    if any(f in t for f in _PAUSE_FRAGMENTS):
        return True
    # "go ahead" only counts as pause if the utterance is short (not a real question
    # like "Go ahead and explain clock tree synthesis")
    return len(t) <= 50 and "go ahead" in t


# ── Resume Parsing ───────────────────────────────────────────────────────

def parse_resume(resume_text: str) -> dict:
    if not resume_text or len(resume_text.strip()) < 20:
        return {}
    today_str = datetime.now().strftime("%B %Y")
    prompt = f"""Extract from this document. Return ONLY valid JSON:
{{"is_resume":true,"candidate_name":"","email":"","phone":"","level":"fresh_graduate|trained_fresher|experienced_junior|experienced_senior",
"years_experience":0,"skills":[],"tools":[],"key_projects":[{{"name":"project name","description":"1-2 sentence summary of what was done, role, node, challenges"}}],"domain":"","education":""}}

Today's date: {today_str}

Rules:
- is_resume: true ONLY if this document is an actual resume/CV. Set false if it is a payslip,
  salary slip, offer letter, invoice, ID card, certificate, mark sheet, bank statement,
  or any other non-resume document. If false, still extract candidate_name if visible,
  but leave all other fields empty/default.
- email: extract email address if present, empty string if not found
- phone: extract phone number if present, empty string if not found

- years_experience: TOTAL professional/industrial work experience in DECIMAL YEARS.
  Look ONLY inside sections titled (case-insensitive):
    "Experience", "Work Experience", "Professional Experience",
    "Industrial Experience", "Employment", "Career", "Internship", "Internships"
  IGNORE these sections entirely (do NOT count toward experience):
    "Education", "Academic", "Projects", "Personal Projects", "Certifications",
    "Training", "Courses", "Achievements", "Publications"

  Two extraction modes — use BOTH and pick the LARGER value:

  MODE A — DIRECT MENTION:
    If the resume says it explicitly, use that number.
    Examples:
      "5 years of experience"            → 5.0
      "2.5 years in VLSI"                → 2.5
      "6 months internship"              → 0.5
      "1 year 8 months as DV engineer"   → 1.67

  MODE B — COMPUTE FROM DATE RANGES:
    Find every date range under an experience section and SUM the durations.
    A date range looks like:  "<start month/year> – <end month/year>" (any dash: -, –, —, "to")
    Recognize these formats (case-insensitive):
      "June 2025 - Dec 2025"             → 6 months = 0.5
      "Jun 2024 to Present"              → from Jun 2024 to {today_str} (compute)
      "06/2024 – 09/2024"                → 3 months = 0.25
      "2022 - 2024"                      → 24 months = 2.0   (year-only: assume Jan)
      "Aug 2023 - current"               → from Aug 2023 to today
    "Present", "Current", "Now", "Till date", "Ongoing" all mean {today_str}.
    Compute: months = (end_year - start_year) * 12 + (end_month - start_month)
    Sum across ALL listed positions, then divide by 12 for years (round to 2 decimals).
    DO NOT count overlapping ranges twice — if two roles overlap, only count the union.
    DO NOT count internships that are listed under "Projects" or "Training".

  Final value = max(MODE A result, MODE B result).
  If candidate is clearly a fresher / student with NO work or internship dates → 0.
  NEVER confuse months with years (6 months is 0.5, NOT 6).
  Cap the value at 50.

- level: classify based on years_experience and resume content
    fresh_graduate     = 0 years, no internship
    trained_fresher    = 0–1 year, has internship/training only
    experienced_junior = 1–5 years professional
    experienced_senior = 5+ years professional

- skills: VLSI/EDA specific only
- tools: EDA tool names (ICC2, PrimeTime, Calibre, Virtuoso, VCS, etc.)
- key_projects: list of objects with "name" and "description" (1-2 sentence summary including role, technology node, key challenges). Extract ALL projects.
- domain: the candidate's PRIMARY VLSI specialization. Choose exactly one, deciding from the TOOLS and PROJECTS as a whole (not a single keyword):
    analog_layout — hand-drawn, transistor-level custom IC layout in Cadence Virtuoso:
      device matching & symmetry, op-amps, LDOs, bandgap references, PLLs, VCOs, ADCs,
      current mirrors, shielding, parasitic-aware layout, ESD / latch-up, EM/IR at the
      device level. Tools: Virtuoso, Layout XL/Suite, Assura, PVS (Calibre for DRC/LVS).
      IMPORTANT: analog-layout engineers also say "standard cell layout" and "DRC/LVS
      clean" — those phrases ALONE do NOT make it physical_design. If the work is
      DRAWING layout by hand in Virtuoso, it is analog_layout.
    physical_design — digital RTL-to-GDSII implementation: synthesis, floorplan,
      placement, CTS, routing, STA / setup-hold timing closure, power planning, IR/EM
      signoff, ECO, congestion. Tools: Innovus, ICC2, Fusion Compiler, PrimeTime, Tempus.
    design_verification — functional verification: SystemVerilog/UVM testbenches,
      assertions, functional coverage, simulation/regressions. Tools: VCS, Questa, Xcelium.
  Rule of thumb: Virtuoso + op-amp/LDO/PLL/VCO layout + device matching ⇒ analog_layout;
  Innovus/ICC2 + timing closure/ECO ⇒ physical_design; UVM/testbench/coverage ⇒
  design_verification. If genuinely ambiguous, leave "".

RESUME:
{resume_text[:3000]}

JSON:"""
    for attempt in range(3):
        try:
            _rp_t0 = time.time()
            raw, _rp_usage = call_llm([{"role": "user", "content": prompt}], temperature=0.1, max_tokens=800)
            _rp_ms = round((time.time() - _rp_t0) * 1000)
            threading.Thread(target=database.log_llm_call, args=(
                "", "LLM_resume_parse", RUNTIME_CONFIG.get("qgen_model", ""),
                _rp_usage.get("input_tokens", 0), _rp_usage.get("output_tokens", 0),
                _rp_ms, _rp_usage.get("cost_usd", 0.0)), daemon=True).start()
            parsed = safe_json(raw)
            if parsed and parsed.get("candidate_name"):
                log.info(f"[Resume] Parsed on attempt {attempt+1}: {parsed.get('candidate_name')}")
                return parsed
            log.info(f"[Resume] Attempt {attempt+1}: empty result, retrying...")
        except Exception as e:
            log.error(f"[Resume] Attempt {attempt+1} failed: {e}")
    return {}


# ── STT ──────────────────────────────────────────────────────────────────

# VLSI domain keywords for STT accuracy boosting
VLSI_KEYWORDS = [
    # Physical Design
    "ICC2", "PrimeTime", "Calibre", "Innovus", "Genus", "Design Compiler",
    "floorplan", "floorplanning", "placement", "routing", "CTS", "clock tree synthesis",
    "STA", "static timing analysis", "DRC", "LVS", "DFM", "OPC",
    "setup time", "hold time", "slack", "WNS", "TNS", "skew",
    "IR drop", "EM", "electromigration", "decap", "power grid",
    "OCV", "AOCV", "POCV", "MMMC", "MCMM", "signoff",
    "ECO", "buffer insertion", "cell swapping", "useful skew",
    "congestion", "utilization", "blockage", "macro", "standard cell",
    "NDR", "antenna", "via", "metal layer", "GDSII", "LEF", "DEF",
    "netlist", "synthesis", "tapeout", "PDK",
    # Analog Layout
    "Virtuoso", "Spectre", "Assura", "PEX", "Cadence",
    "matching", "common centroid", "interdigitation", "guard ring",
    "parasitic", "parasitic extraction", "LDE", "STI stress", "WPE",
    "Pelgrom", "FinFET", "CMOS", "NMOS", "PMOS",
    "current mirror", "OTA", "LDO", "bandgap", "PLL", "ADC", "DAC",
    "latch-up", "ESD", "substrate noise", "shielding",
    # Design Verification
    "SystemVerilog", "UVM", "UVM RAL", "SVA", "assertions",
    "VCS", "Questa", "Xcelium", "JasperGold",
    "testbench", "driver", "monitor", "sequencer", "scoreboard",
    "functional coverage", "code coverage", "coverpoint", "cross coverage",
    "constrained random", "formal verification", "simulation",
    "AXI", "AHB", "APB", "PCIe", "DDR", "AMBA",
    "regression", "waveform", "debug",
]

# Deepgram keywords format: "word:boost" (boost 1-10). Multi-word entries
# must be URL-encoded — unencoded spaces would make the query string invalid → 400.
_DG_KEYWORDS = "&".join(f"keywords={quote(k)}:5" for k in VLSI_KEYWORDS[:50])

# Generic STT prompt — fallback when domain is unknown or its file is missing.
_OPENAI_STT_PROMPT = (
    "This is a VLSI semiconductor technical interview. "
    "Common terms: ICC2, PrimeTime, Calibre, Innovus, Virtuoso, VCS, Questa, "
    "CTS, STA, DRC, LVS, OCV, AOCV, POCV, MMMC, ECO, NDR, GDSII, LEF, DEF, "
    "floorplanning, placement, routing, clock tree synthesis, static timing analysis, "
    "setup time, hold time, slack, WNS, TNS, IR drop, electromigration, "
    "SystemVerilog, UVM, UVM RAL, SVA, testbench, constrained random, "
    "common centroid, interdigitation, guard ring, Pelgrom, FinFET, LDE, "
    "parasitic extraction, bandgap, PLL, OTA, LDO, current mirror, "
    "AXI, AHB, APB, PCIe, DDR, tapeout, PDK, signoff."
)

# Per-domain STT prompt cache (loaded lazily from stt_prompts/<domain>.txt).
# Whisper / gpt-4o-mini-transcribe prompt is capped at 224 tokens, so each
# domain file is sized to fit within that budget with VLSI vocabulary only
# relevant to that domain — giving better biasing than a generic prompt.
_STT_PROMPT_DIR = os.path.join(os.path.dirname(__file__), "stt_prompts")
_STT_PROMPT_CACHE: dict[str, str] = {}

def _get_stt_prompt(domain: str) -> str:
    """Return the STT prompt for the given domain (cached). Falls back to the generic prompt."""
    if not domain:
        return _OPENAI_STT_PROMPT
    if domain in _STT_PROMPT_CACHE:
        return _STT_PROMPT_CACHE[domain]
    path = os.path.join(_STT_PROMPT_DIR, f"{domain}.txt")
    try:
        with open(path, "r") as f:
            text = f.read().strip()
        if text:
            _STT_PROMPT_CACHE[domain] = text
            log.info(f"[STT] Loaded domain prompt: {domain} ({len(text)} chars)")
            return text
    except FileNotFoundError:
        log.info(f"[STT] No prompt file for domain '{domain}' — using generic")
    except Exception as e:
        log.error(f"[STT] Failed to load prompt for '{domain}': {e}")
    _STT_PROMPT_CACHE[domain] = _OPENAI_STT_PROMPT
    return _OPENAI_STT_PROMPT


_STT_HALLUCINATION_RE = re.compile(
    r"^(thank you( for watching| for listening)?\.?|thanks for watching\.?"
    r"|please subscribe\.?|you|\.+|,+|\s+)$",
    re.IGNORECASE,
)

def _is_stt_hallucination(text: str) -> bool:
    if not text:
        return False
    if "This is a VLSI" in text or "VLSI semiconductor" in text or "Common terms:" in text:
        return True
    if _STT_HALLUCINATION_RE.match(text.strip()):
        return True
    return False

def transcribe_audio(audio_bytes: bytes, ext: str = "webm", domain: str = "") -> tuple[str, int, dict]:
    """Returns (transcript, latency_ms, stt_usage) where stt_usage has cost_usd and token counts when available."""
    provider = RUNTIME_CONFIG.get("stt_provider", "openai")
    model = RUNTIME_CONFIG.get("stt_model", "gpt-4o-mini-transcribe")
    tmp_path = None
    t0 = time.time()

    # Inworld STT
    if provider == "inworld" and INWORLD_API_KEY:
        try:
            audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
            # Map common audio extensions to Inworld encoding names
            enc_map = {"webm": "AUTO_DETECT", "wav": "LINEAR16", "mp3": "MP3", "ogg": "OGG_OPUS", "flac": "FLAC"}
            encoding = enc_map.get(ext, "AUTO_DETECT")
            r = http_requests.post("https://api.inworld.ai/stt/v1/transcribe",
                headers={"Authorization": f"Basic {INWORLD_API_KEY}", "Content-Type": "application/json"},
                json={"model": model if model.startswith("inworld/") else "inworld/inworld-stt-1",
                      "audioEncoding": encoding, "sampleRateHertz": 16000, "audio": audio_b64},
                timeout=15)
            r.raise_for_status()
            data = r.json()
            text = data.get("transcript", data.get("text", "")).strip()
            latency = round((time.time() - t0) * 1000)
            if _is_stt_hallucination(text):
                log.warning(f"[STT] Inworld/{model} {latency}ms — HALLUCINATION filtered: \"{text}\"")
                return "", latency, {}
            log.info(f"[STT] Inworld/{model} {latency}ms — {len(text)} chars")
            return text, latency, {}
        except Exception as e:
            log.error(f"[STT] Inworld error: {e}, falling back to OpenAI")

    # Deepgram STT with VLSI keyword boosting
    if provider == "deepgram" and DEEPGRAM_API_KEY:
        try:
            url = f"https://api.deepgram.com/v1/listen?model={model}&language=en&smart_format=true&{_DG_KEYWORDS}"
            r = http_requests.post(url,
                headers={"Authorization": f"Token {DEEPGRAM_API_KEY}", "Content-Type": f"audio/{ext}"},
                data=audio_bytes, timeout=15)
            r.raise_for_status()
            data = r.json()
            alt = data.get("results", {}).get("channels", [{}])[0].get("alternatives", [{}])[0]
            text = alt.get("transcript", "").strip()
            latency = round((time.time() - t0) * 1000)
            if _is_stt_hallucination(text):
                log.warning(f"[STT] Deepgram/{model} {latency}ms — HALLUCINATION filtered: \"{text}\"")
                return "", latency, {}
            log.info(f"[STT] Deepgram/{model} {latency}ms — {len(text)} chars")
            return text, latency, {}
        except Exception as e:
            log.error(f"[STT] Deepgram error: {e}, falling back to OpenAI")

    # OpenAI STT with VLSI domain prompt — domain-specific if provided, generic otherwise.
    stt_prompt = _get_stt_prompt(domain)
    try:
        with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as f:
            f.write(audio_bytes); tmp_path = f.name
        with open(tmp_path, "rb") as audio_file:
            stt_model = model if provider == "openai" else "gpt-4o-mini-transcribe"
            response = openai_client.audio.transcriptions.create(
                model=stt_model,
                file=audio_file, language="en",
                prompt=stt_prompt,
            )
        latency = round((time.time() - t0) * 1000)
        text = response.text.strip() if hasattr(response, "text") else str(response).strip()
        stt_usage = {}
        if hasattr(response, "usage") and response.usage:
            in_tok = getattr(response.usage, "input_tokens", 0) or 0
            out_tok = getattr(response.usage, "output_tokens", 0) or 0
            stt_cost = _calc_llm_cost(stt_model, in_tok, out_tok)
            stt_usage = {"input_tokens": in_tok, "output_tokens": out_tok, "cost_usd": stt_cost, "model": stt_model}
            log.info(f"[STT] OpenAI/{stt_model} {latency}ms — {len(text)} chars | in={in_tok} out={out_tok} ${stt_cost:.4f}")
        else:
            log.info(f"[STT] OpenAI/{stt_model} {latency}ms — {len(text)} chars (domain={domain or 'generic'})")
        if _is_stt_hallucination(text):
            log.warning(f"[STT] OpenAI/{stt_model} {latency}ms — HALLUCINATION filtered: \"{text}\"")
            return "", latency, stt_usage
        return text, latency, stt_usage
    except Exception as e:
        log.error(f"[STT] Error: {e}")
        return "", round((time.time() - t0) * 1000), {}
    finally:
        if tmp_path:
            try: os.unlink(tmp_path)
            except: pass


@app.websocket("/ws/audio")
async def ws_audio(ws: WebSocket):
    """WebSocket for audio streaming — browser handles VAD."""
    await ws.accept()
    sid = ws.query_params.get("session_id", "")
    await ws.send_json({"event": "connected", "vad": "browser"})
    log.info(f"[WS] Audio stream connected (session={sid}, vad=browser)")

    try:
        while True:
            await ws.receive_bytes()
    except WebSocketDisconnect:
        log.info(f"[WS] Audio stream disconnected (session={sid})")
    except Exception as e:
        log.error(f"[WS] Error: {e}")


# ── TTS ──────────────────────────────────────────────────────────────────

def synthesize_speech(text: str) -> tuple[str, int]:
    """Returns (base64_audio, latency_ms)."""
    if not RUNTIME_CONFIG.get("tts_enabled", True) or not text:
        return "", 0
    # Underscores read oddly aloud; strip them for TTS only (UI keeps them).
    text = text.replace("_", " ")
    provider = RUNTIME_CONFIG.get("tts_provider", "deepgram")
    voice = RUNTIME_CONFIG.get("tts_voice", "aura-asteria-en")
    t0 = time.time()

    # Deepgram
    if provider == "deepgram" and DEEPGRAM_API_KEY:
        try:
            r = http_requests.post(f"https://api.deepgram.com/v1/speak?model={voice}",
                headers={"Authorization": f"Token {DEEPGRAM_API_KEY}", "Content-Type": "application/json"},
                json={"text": text[:2000]}, timeout=15)
            r.raise_for_status()
            latency = round((time.time() - t0) * 1000)
            log.info(f"[TTS] Deepgram {latency}ms — {len(text)} chars")
            return base64.b64encode(r.content).decode(), latency
        except Exception as e:
            log.error(f"[TTS] Deepgram error: {e}")

    # Kugel
    if provider == "kugel" and KUGEL_API_KEY:
        wav = _kugel_tts(text[:2000], voice)
        latency = round((time.time() - t0) * 1000)
        if wav:
            log.info(f"[TTS] Kugel {latency}ms — {len(text)} chars (voice={voice})")
            return base64.b64encode(wav).decode(), latency

    # Inworld
    if provider == "inworld" and INWORLD_API_KEY:
        try:
            iw_body = {"text": text[:2000], "voiceId": voice or INWORLD_VOICE_ID, "modelId": INWORLD_MODEL_ID}
            if "sia" in (voice or "").lower():
                iw_body["audioConfig"] = {"speakingRate": 1.25}
            r = http_requests.post("https://api.inworld.ai/tts/v1/voice",
                headers={"Authorization": f"Basic {INWORLD_API_KEY}", "Content-Type": "application/json"},
                json=iw_body, timeout=15)
            r.raise_for_status()
            latency = round((time.time() - t0) * 1000)
            log.info(f"[TTS] Inworld {latency}ms — {len(text)} chars")
            data = r.json() if "json" in r.headers.get("content-type", "") else None
            if data: return data.get("audioContent", base64.b64encode(r.content).decode()), latency
            return base64.b64encode(r.content).decode(), latency
        except Exception as e:
            log.error(f"[TTS] Inworld error: {e}")

    # OpenAI TTS (fallback — use valid OpenAI voice)
    _OPENAI_VOICES = {"nova", "shimmer", "echo", "onyx", "fable", "alloy", "ash", "sage", "coral"}
    if OPENAI_API_KEY:
        try:
            oai_voice = voice if voice in _OPENAI_VOICES else "nova"
            response = openai_client.audio.speech.create(model="tts-1", voice=oai_voice, input=text[:2000])
            latency = round((time.time() - t0) * 1000)
            log.info(f"[TTS] OpenAI {latency}ms — {len(text)} chars")
            return base64.b64encode(response.content).decode(), latency
        except Exception as e:
            log.error(f"[TTS] OpenAI error: {e}")

    return "", round((time.time() - t0) * 1000)


# ── Dynamic Interview Prompts (loaded from files) ───────────────────────

_PROMPTS_DIR = os.path.join(os.path.dirname(__file__), "prompts")

def _load_prompt(level: str, domain: str) -> str:
    """Load prompt from file. fresh_graduate and trained_fresher both use the
    experienced_junior prompts — the easier 'what is X' prompts were dropped
    because trained-fresher questions were testing too low. Falls back to
    experienced_junior_physical_design if the requested file is missing."""
    if level in ("fresh_graduate", "trained_fresher"):
        level = "experienced_junior"
    filename = f"{level}_{domain}.md"
    filepath = os.path.join(_PROMPTS_DIR, filename)
    try:
        with open(filepath, "r") as f:
            prompt = f.read()
        log.info(f"[Prompt] Loaded {filename}")
        return prompt
    except FileNotFoundError:
        log.warning(f"[Prompt] {filename} not found, falling back to experienced_junior_physical_design.md")
        fallback = os.path.join(_PROMPTS_DIR, "experienced_junior_physical_design.md")
        with open(fallback, "r") as f:
            return f.read()

# Cache loaded prompts in memory
_PROMPT_CACHE = {}

def get_interview_prompt(level: str, domain: str) -> str:
    """Get prompt from cache or load from file."""
    key = (level, domain)
    if key not in _PROMPT_CACHE:
        _PROMPT_CACHE[key] = _load_prompt(level, domain)
    return _PROMPT_CACHE[key]

# Keep _BASE for backward compatibility (admin prompt viewer, playground)
_BASE = _load_prompt("experienced_junior", "physical_design")


def _norm_expected_points(ep):
    """Normalize expected_points to a list of (text, weight) tuples. Tolerates the
    old string format (treated as 'core') and the new weighted-object format."""
    out = []
    for p in ep or []:
        if isinstance(p, dict):
            t = str(p.get("point", "")).strip()
            w = str(p.get("weight", "core")).lower()
            w = "core" if w not in ("core", "extra") else w
        elif isinstance(p, str):
            t, w = p.strip(), "core"
        else:
            continue
        if t:
            out.append((t, w))
    return out



def generate_expected_points(question: str, domain: str, level: str, session: dict):
    """Background LLM call to generate expected key points for a question, each tagged
    with a weight (core = essential, extra = nice-to-have). Stored on the conversation
    entry so the next turn can (a) steer follow-ups toward MISSING CORE points only and
    (b) give the evaluator an explicit importance-weighted reference set."""
    if not question or _is_pause_prompt(question) or hr_interview.is_hr(session):
        return   # HR answers have no technical key points
    # Skip greetings / non-technical questions
    q_lower = question.lower()
    if any(phrase in q_lower for phrase in ["tell me about yourself", "introduce yourself",
                                            "thank you", "welcome", "good morning",
                                            "good afternoon", "good evening"]):
        return

    # System message is static per domain+level — gets cached by Bedrock/Claude
    system_msg = (f"You are a VLSI {domain.replace('_', ' ')} expert evaluator. "
                  f"For the interview question, list 3-5 KEY POINTS expected in a good answer "
                  f"from a {level.replace('_', ' ')} candidate. Tag each point's weight: "
                  f"\"core\" = essential to show real understanding (1-3 of these), "
                  f"\"extra\" = a nice-to-have detail. Each point is 1 short sentence (under 15 words). "
                  f"Return ONLY a valid JSON array of objects, no markdown. "
                  f"Example: [{{\"point\":\"...\",\"weight\":\"core\"}},{{\"point\":\"...\",\"weight\":\"extra\"}}]")
    user_msg = f'Question: "{question}"'

    try:
        t0 = time.time()
        raw, usage = call_llm([{"role": "system", "content": system_msg},
                               {"role": "user", "content": user_msg}],
                              temperature=0.0, max_tokens=400)
        ms = round((time.time() - t0) * 1000)
        points = safe_json(raw)
        # Fallback: if truncated JSON array, try to salvage complete entries
        if points is None and "[" in raw:
            truncated = re.sub(r'```json|```', '', raw).strip()
            # Find last complete string entry before truncation
            last_quote = truncated.rfind('"')
            if last_quote > 0:
                candidate = truncated[:last_quote + 1].rstrip().rstrip(',') + "]"
                if not candidate.startswith("["):
                    candidate = "[" + candidate.split("[", 1)[-1]
                points = safe_json(candidate)
        obs = _obs_entry("LLM_expected_points", RUNTIME_CONFIG["qgen_model"], ms, "success",
                         input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                         cost_usd=usage["cost_usd"])
        conv = session.get("conversation", [])
        if isinstance(points, list) and points:
            # Locate the turn by scanning from the end (positional index — do NOT use
            # list.index(), which matches by value and can hit an earlier duplicate turn).
            turn_idx = next((i for i in range(len(conv) - 1, -1, -1)
                             if conv[i].get("question") == question), None)
            if turn_idx is not None:
                conv[turn_idx]["expected_points"] = points
                # Atomic DB patch — avoids full read-modify-write race with the session blob.
                database.update_session_expected_points(session["id"], turn_idx, points)
            log.info(f"[ExpectedPts] {ms}ms | {len(points)} points | ${usage['cost_usd']:.4f}")
        # Persist cost as an atomic array-append (not an in-memory append that a later
        # full-save would double-count), then invalidate the stale cache so the next
        # read repopulates from Postgres — which now holds the patch.
        database.append_session_obs_log(session["id"], obs)
        redis_cache.delete_session(session["id"])
    except Exception as e:
        log.error(f"[ExpectedPts] Failed: {e}")


def classify_question_tags(session, question: str):
    """Background agent that labels a freshly-asked question by comparing it with the
    PREVIOUS question and the candidate's ANSWER to it. It decides:
      - is_followup: does this continue the same thread, or open a new topic?
      - is_scenario: is it a hypothetical debug/what-if the candidate didn't describe?
      - qtype: PROJECT / CONCEPT / SCENARIO (feeds the 40/40/20 mix steering).
    Runs OFF the hot path (like expected-points) so it never delays the question the
    candidate hears. Writes the flags onto the conversation entry and persists them,
    so the next turn's steering can read them."""
    if not question or _is_pause_prompt(question) or hr_interview.is_hr(session):
        return   # HR: follow-up and category are set when the question is stored
    conv = session.get("conversation", [])
    idx = next((i for i in range(len(conv) - 1, -1, -1)
                if conv[i].get("question") == question), None)
    if idx is None:
        return
    # Never classify the opening greeting itself.
    if conv[idx].get("is_greeting"):
        return
    prev = conv[idx - 1] if idx > 0 else None
    prev_q = (prev or {}).get("question", "")
    prev_a = (prev or {}).get("answer", "")
    prev_was_followup = bool((prev or {}).get("is_followup"))
    # The previous turn being the greeting/intro means THIS is the first real
    # technical question — it can never be a follow-up of an intro. Keyed off the
    # explicit is_greeting flag, not the greeting wording (which varies).
    prev_is_intro = (not prev_q) or bool((prev or {}).get("is_greeting"))

    system_msg = (
        "You label one interview question. Compare the NEW question with the PREVIOUS "
        "question and the candidate's ANSWER to it. Return ONLY JSON: "
        '{"followup": true/false, "scenario": true/false, "type": "PROJECT|CONCEPT|SCENARIO", '
        '"concept": "<the specific technical concept, 1-4 words, lowercase>"}.\n'
        "concept = the main thing the NEW question tests, as specific as possible "
        "(e.g. 'electromigration', 'clock gating', 'setup vs hold', 'congestion debug', "
        "'uvm factory'), not a broad area like 'timing' or 'physical design'.\n"
        "followup=true if the NEW question stays on the SAME topic/thread — drilling the "
        "previous answer, asking for a missing detail, or reacting to something they just "
        "said; false if it opens a NEW topic. A different concept in the same broad area "
        "(e.g. synthesis after a question on place-and-route outputs) is a NEW topic, not a follow-up.\n"
        "scenario=true if the NEW question is a hypothetical symptom / what-if the candidate "
        "did NOT already describe and must reason through.\n"
        "type=PROJECT if it is about their own work/projects; CONCEPT if it is a clean "
        "standalone fundamentals question; SCENARIO if it is a hypothetical.")
    cur = _curriculum_domain(session)
    entry_now = conv[idx]
    if cur:
        system_msg += ('\nAlso return "subtopic": the NUMBER of the curriculum sub-topic the NEW '
                       "question is about (the closest one), from this list:\n"
                       + curriculum.numbered_subtopics(cur))
    # What the interviewer was told to do for this question — a strong hint for both labels.
    hint = ""
    if entry_now.get("followup_requested"):
        hint = ("\nINTERVIEWER INSTRUCTION for the NEW question: ask a follow-up on a point the "
                "candidate missed in the previous answer.")
    elif entry_now.get("target_subtopic"):
        tgt = entry_now["target_subtopic"]
        num = (curriculum.SUBTOPICS[cur].index(tgt) + 1) if cur and tgt in curriculum.SUBTOPICS[cur] else ""
        hint = (f"\nINTERVIEWER INSTRUCTION for the NEW question: ask a NEW question on sub-topic "
                f"{num}. {tgt}. Use that number only if the NEW question is really about it; "
                "otherwise return the sub-topic it is actually about.")
    user_msg = (f"PREVIOUS question: {prev_q or '(none — first question)'}\n"
                f"Candidate ANSWER: {prev_a or '(none)'}\n"
                f"NEW question: {question}{hint}")
    try:
        t0 = time.time()
        raw, usage = call_llm([{"role": "system", "content": system_msg},
                               {"role": "user", "content": user_msg}],
                              temperature=0.0, max_tokens=110)
        ms = round((time.time() - t0) * 1000)
        data = safe_json(raw) or {}
        concept = _norm_concept(data.get("concept"))
        subtopic = ""
        if cur:
            try:
                n, subs = int(str(data.get("subtopic", "")).strip().rstrip(".")), curriculum.SUBTOPICS[cur]
                subtopic = subs[n - 1] if 1 <= n <= len(subs) else ""
            except ValueError:
                subtopic = ""
        is_followup = bool(data.get("followup"))
        is_scenario = bool(data.get("scenario"))
        qtype = str(data.get("type", "")).upper()
        if qtype not in ("PROJECT", "CONCEPT", "SCENARIO"):
            qtype = "SCENARIO" if is_scenario else "CONCEPT"
        # Keep the scenario flag consistent with the type verdict.
        if qtype == "SCENARIO":
            is_scenario = True
        # A first technical question is never a follow-up of the intro.
        if prev_is_intro:
            is_followup = False
        # Never chain two follow-ups in a row (deterministic backstop).
        if is_followup and prev_was_followup:
            is_followup = False
        # A follow-up belongs to its main question's sub-topic (the tagger often picks a
        # neighbouring one for a follow-up, e.g. DIBL after a Vt-scaling question).
        prev_sub = (prev or {}).get("subtopic") or (prev or {}).get("target_subtopic")
        if is_followup and prev_sub:
            subtopic = prev_sub
        entry = conv[idx]
        obs = _obs_entry("LLM_tag_classify", RUNTIME_CONFIG["qgen_model"], ms, "success",
                         input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                         cost_usd=usage["cost_usd"])
        entry["is_followup"] = is_followup
        entry["is_scenario"] = is_scenario
        entry["qtype"] = qtype
        entry["concept"] = concept
        if subtopic:
            entry["subtopic"] = subtopic
        # Atomic DB patches — avoid full read-modify-write race with the session blob.
        # Persist the cost as an array-append (not an in-memory append a later full-save
        # would double-count), then invalidate the stale cache so the next read
        # repopulates from Postgres — which now holds these patches.
        database.update_session_question_tags(session["id"], idx, is_followup, is_scenario, qtype, concept,
                                              subtopic)
        database.append_session_obs_log(session["id"], obs)
        redis_cache.delete_session(session["id"])
        log.info(f"[TagClassify] {ms}ms followup={is_followup} scenario={is_scenario} type={qtype} "
                 f"concept={concept!r} subtopic={subtopic!r}")
    except Exception as e:
        log.error(f"[TagClassify] Failed: {e}")



# Per-domain job descriptions. Used only for a domain with no curriculum in curriculum.py
# (every current domain has one, so the curriculum is the interview scope).
try:
    from job_descriptions import render_job_description
except Exception as _jd_e:  # keep the app running even if the JD file is missing
    log.warning(f"[JD] job_descriptions unavailable ({_jd_e}) — falling back to résumé scope")
    def render_job_description(domain):
        return ""


_JUNIOR_LEVELS = ("fresh_graduate", "trained_fresher", "experienced_junior")


# ── Curriculum (replaces the question bank) ─────────────────────────────────────────
# Every question must be on a module / sub-topic of the domain's curriculum (curriculum.py).
# Each new main question gets one TARGET sub-topic, picked by the server: sub-topics this
# student has never been asked come first, rotating across modules. Each question is tagged
# with its sub-topic (classify_question_tags) and saved as subtopics_asked in the history.
try:
    import curriculum
except Exception as _cur_e:
    curriculum = None
    log.warning(f"[Curriculum] curriculum.py unavailable ({_cur_e}) — interviews fall back to the JD scope")


# Trainer review of the key points (Admin → Curriculum), stored in app_config as
# {"<sub-topic id>": {points, status, note, updated_by, updated_at}} — only edited sub-topics;
# the rest use the draft points in curriculum_points.py. Cached for 60 s.
CURRICULUM_REVIEW_KEY = "curriculum_review"
CURRICULUM_REVIEW_STATUSES = ("draft", "approved", "needs_change")
_curriculum_review_cache = {"data": {}, "at": 0.0}


def _curriculum_review(force: bool = False) -> dict:
    if force or time.time() - _curriculum_review_cache["at"] > 60:
        data = database.get_app_config(CURRICULUM_REVIEW_KEY)
        _curriculum_review_cache.update(data=data if isinstance(data, dict) else {}, at=time.time())
    return _curriculum_review_cache["data"]


def _key_points(subtopic: str) -> list:
    """Key points the interviewer tests for a sub-topic: the trainer-edited ones if saved,
    else the draft from curriculum_points.py."""
    entry = _curriculum_review().get(subtopic) or {}
    return entry.get("points") or (curriculum.key_points(subtopic) if curriculum is not None else [])


def _curriculum_domain(session) -> str:
    """The session's domain if it has a curriculum, else ''."""
    d = session.get("resume", {}).get("domain", "physical_design")
    return d if curriculum is not None and d in curriculum.CURRICULA else ""


def _commit_reference(session):
    """The turn's question has been asked: record the offered curriculum target, so neither
    this interview nor (via subtopics_asked) later ones target it again first. Returns the
    target (or None) so it can be stored on the new conversation entry as a tagger hint."""
    target = session.pop("_target_this_turn", None)
    if target and target not in session.setdefault("subtopic_targets", []):
        session["subtopic_targets"].append(target)
    return target


def _new_question_entry(session, question, target, followup_nudge) -> dict:
    """Conversation entry for a freshly asked question, with what the interviewer was told
    to do (target sub-topic / follow-up requested) — the tag classifier uses it as a hint."""
    entry = {"question": question, "answer": None, "turn": session["turn"]}
    if target:
        entry["target_subtopic"] = target
    if followup_nudge:
        entry["followup_requested"] = True
    if hr_interview.is_hr(session):
        entry["is_followup"] = bool(followup_nudge)
        if hr_interview.is_unscored(target):
            entry["unscored"] = True
    return entry


def _dup_retry_instruction(session, dup: str) -> str:
    """Regenerate instruction after a repeat was caught: a different concept, but still on
    this turn's target sub-topic (a plain 'completely different topic' left the curriculum)."""
    target = session.get("_target_this_turn")
    where = (f"Ask a DIFFERENT question on the TARGET SUB-TOPIC {target}: another concept or angle "
             "within it." if target else "Ask about a COMPLETELY DIFFERENT concept.")
    return (f"STOP — your question is nearly identical to one already asked: \"{dup[:120]}\". "
            f"{where} Do not rephrase the same question.")


def _current_subtopic(session) -> str:
    """Sub-topic of the latest question: the tagger's label, else the target it was asked on."""
    for e in reversed(session.get("conversation", [])):
        if e.get("question") and not e.get("is_greeting") and not _is_pause_prompt(e["question"]):
            return e.get("subtopic") or e.get("target_subtopic") or ""
    return ""


def _subtopics_now(session) -> list:
    """Sub-topics of this interview: the tagger's label per question, then the targets given."""
    out = [e["subtopic"] for e in session.get("conversation", []) if e.get("subtopic")]
    out += session.get("subtopic_targets", [])
    return list(dict.fromkeys(out))


def _project_subtopics(session, domain) -> list:
    """Curriculum sub-topics the candidate's projects clearly involved (one gpt-4.1-mini call per
    interview, cached in the session) — the PROJECT turn targets one of these, so a project
    question is about something they actually did."""
    if "_project_subtopics" in session:
        return session["_project_subtopics"]
    projects = session.get("resume", {}).get("key_projects") or []
    text = "\n".join(f"- {p.get('name', '')}: {p.get('description', '')}" if isinstance(p, dict) else f"- {p}"
                     for p in projects)
    subs = []
    if text.strip():
        try:
            raw, _ = call_llm([{"role": "user", "content":
                "Candidate's projects:\n" + text + "\n\nWhich of these curriculum sub-topics are HANDS-ON "
                "work the candidate must have done themselves in these projects (steps they ran, decisions "
                "they made, problems they fixed)? Do NOT include background theory the project only relies "
                "on (device physics, fabrication process, number systems, Linux basics) unless the project "
                "description says they worked on it. Return ONLY a JSON list of up to 12 sub-topic NUMBERS, "
                "most relevant first; [] if none.\n\n"
                + curriculum.numbered_subtopics(domain)}],
                model_id="gpt-4.1-mini", temperature=0, max_tokens=120)
            parsed = safe_json(raw)
            if not isinstance(parsed, list):
                m = re.search(r"\[.*?\]", raw or "", re.DOTALL)
                parsed = json.loads(m.group()) if m else []
            all_subs = curriculum.SUBTOPICS[domain]
            for x in parsed:
                try:
                    n = int(x)
                except (TypeError, ValueError):
                    continue
                if 1 <= n <= len(all_subs):
                    subs.append(all_subs[n - 1])
        except Exception as e:
            log.warning(f"[Curriculum] project sub-topic mapping failed: {e}")
    session["_project_subtopics"] = list(dict.fromkeys(subs))
    log.info(f"[Curriculum] project sub-topics: {session['_project_subtopics']}")
    return session["_project_subtopics"]


def _pick_subtopic(session, prev_sessions, domain, only=None) -> str:
    """Target sub-topic for the next new question: not yet in this interview; fewest times
    asked in earlier interviews (never-asked first); the module furthest below its weighted
    share in this interview (curriculum.module_weights: big modules get more turns); a
    per-student, per-interview shuffle breaks ties."""
    import random, hashlib
    before = {}
    for ps in prev_sessions:
        if ps.get("session_id") == session.get("id"):
            continue
        for s in ps.get("subtopics_asked") or []:
            before[s] = before.get(s, 0) + 1
    now = _subtopics_now(session)
    mod_now = {}
    for s in now:
        m = curriculum.module_of(s)
        mod_now[m] = mod_now.get(m, 0) + 1
    user_key = (session.get("resume", {}).get("email") or str(session.get("id", ""))).strip().lower()
    seed = (int(hashlib.md5(user_key.encode()).hexdigest(), 16) + len(prev_sessions)) & 0xffffffff
    order = list(curriculum.SUBTOPICS[domain])
    random.Random(seed).shuffle(order)
    weight = curriculum.module_weights(domain)
    cands = [(i, s) for i, s in enumerate(order) if s not in now] or list(enumerate(order))
    if only:   # project turn: only sub-topics the candidate's project involved (if any left)
        cands = [p for p in cands if p[1] in only] or cands

    def _key(p):
        m = curriculum.module_of(p[1])
        return (before.get(p[1], 0), round((mod_now.get(m, 0) + 1) / weight.get(m, 1.0), 6), p[0])
    return min(cands, key=_key)[1]


def _curriculum_block(domain) -> str:
    """Session-stable curriculum scope (system prompt)."""
    return (f"\n\nCURRICULUM — {curriculum.LABELS.get(domain, domain.upper())}. This is the ONLY "
            "scope of this interview.\n"
            "Every question (concept, project or scenario) must be on one of the modules / "
            "sub-topics below. Do not ask about anything outside this list. Wherever the rules "
            "above mention the JOB DESCRIPTION or the ROLE's skills, use this CURRICULUM and the "
            "TARGET SUB-TOPIC given each turn.\n"
            "- STANDALONE QUESTIONS: most questions are standalone questions on the sub-topic "
            "(CONCEPT type) that do not mention the candidate's project. Do not tie every "
            "question to their project.\n"
            "- PROJECT questions: ask about the part of the candidate's project that falls "
            "under the target sub-topic.\n"
            "- BASIC questions are expected too, not only reasoning ones: for a BASIC target a "
            "direct fundamentals question is fine (e.g. 'What is X and why do we need it?'). "
            "This overrides the 'never a simple What is X' rule above for BASIC targets.\n"
            "- Each turn's TARGET SUB-TOPIC gives the question's type, level, style and the lesson's "
            "key points — follow it.\n"
            "- Vary your wording. The sample lead-ins above ('Okay, tell me one thing —', 'Just walk "
            "me through it') are examples only: use each at most once per interview.\n"
            "Modules and sub-topics:\n" + curriculum.render_curriculum(domain))


# Question plan per new main question, repeating every 4: concept, concept, scenario, project
# (one project turn in four; the curriculum block says most questions are standalone).
_TYPE_CYCLE = ("CONCEPT", "CONCEPT", "SCENARIO", "PROJECT")
_INTERMEDIATE_STYLES = (
    "WHY — why it is done / why it matters, with the reasoning",
    "WHAT-IF — what happens if it is missing, wrong or pushed too far",
    "COMPARE — how it differs from a closely related idea and when you choose each",
    "CHECK/FIX — how you would verify it or fix a problem in it")
_BASIC_STYLES = ("what it is and why it is needed", "how it works, in simple words")
# Persona sample phrases the model overused ("Okay, tell me one thing —" on every question).
_STOCK_OPENERS = ("tell me one thing", "walk me through it", "walk me through", "can you explain")


def _turn_type(n_main: int, project_fit: bool) -> str:
    """Planned type of the next new main question (PROJECT only when a sub-topic of the
    candidate's project is available; otherwise that turn is a CONCEPT)."""
    t = _TYPE_CYCLE[n_main % 4]
    return "CONCEPT" if t == "PROJECT" and not project_fit else t


def _target_directive(session, target: str, level: str, n_main: int, qtype: str = "CONCEPT") -> str:
    """Per-turn TARGET SUB-TOPIC for the next new question: its key points, the question TYPE
    (concept, concept, scenario, project — repeating), its LEVEL and, for an intermediate concept,
    a STYLE that rotates so questions don't all sound alike. First question: BASIC concept.
    Juniors: both concept slots BASIC; other levels: the first BASIC, the second INTERMEDIATE."""
    slot = n_main % 4
    dom = _curriculum_domain(session)
    basic_only = bool(dom) and curriculum.is_basic_only(dom, target)
    if basic_only:   # background module for this domain (e.g. RTL / Fab for PD): basics only
        qtype = "CONCEPT"
    basic = basic_only or (qtype == "CONCEPT" and (slot == 0 or (slot == 1 and level in _JUNIOR_LEVELS)))
    if basic:
        how = ("Level BASIC — one concept, answerable in 2-3 sentences by a fresher who attended "
               f"this lesson; no trade-offs or multi-step reasoning. Ask {_BASIC_STYLES[(n_main // 4) % 2]}.")
    elif qtype == "CONCEPT":
        how = f"Level INTERMEDIATE. Style: {_INTERMEDIATE_STYLES[(n_main // 4) % len(_INTERMEDIATE_STYLES)]}."
    else:
        how = "Level INTERMEDIATE."
    proj_names = ", ".join((p.get("name", "") if isinstance(p, dict) else str(p))
                           for p in session.get("resume", {}).get("key_projects") or [])
    kind = {
        "CONCEPT": "Type CONCEPT — a standalone question on this sub-topic; do NOT mention the "
                   "candidate's project.",
        "SCENARIO": "Type SCENARIO — describe a realistic symptom or situation within this sub-topic "
                    "and ask how they would debug or handle it (not a definition, not a 'difference "
                    "between' question). Not another 'a script fails with an error' style scenario "
                    "if one was already asked.",
        "PROJECT": f"Type PROJECT — name their project ({proj_names}) and ask what they did on this "
                   "sub-topic in it: a decision they made, a problem they hit, or how they checked it."}[qtype]
    pts = _key_points(target)
    pts_line = ("\nKey points of this lesson — test ONE of them (one not already in CONCEPTS ALREADY "
                "COVERED): " + "; ".join(pts) + "." if pts else "")
    asked_lower = " ".join((e.get("question") or "").lower() for e in session.get("conversation", [])
                           if not e.get("is_greeting"))
    used = [p for p in _STOCK_OPENERS if p in asked_lower]
    phrasing = ("\nPhrasing: after a brief neutral acknowledgement, ask the question directly in "
                "your own words." + (f" Already used, do NOT use again: {', '.join(repr(p) for p in used)}."
                                     if used else " Use stock lead-ins like 'tell me one thing' at most once."))
    return (f"\n\nTARGET SUB-TOPIC FOR YOUR NEXT NEW QUESTION: {target}.{pts_line}\n{kind}\n{how}"
            f"{phrasing}\nThis plan overrides the TYPE MIX for this question. Stay inside this "
            "sub-topic, and do not repeat anything in QUESTIONS ALREADY ASKED or CONCEPTS ALREADY COVERED.")


def _build_hr_prompt(session):
    """HR interview turn: a follow-up when the last answer needs one, else the next planned question."""
    email = session.get("resume", {}).get("email", "")
    prev = _answered_previous(email, hr_interview.MODE) if email else []
    session["_prev_questions_cache"] = _previous_questions(prev, session.get("id", ""))
    session["_prev_concepts_cache"] = []
    session.pop("_target_this_turn", None)
    ends_at = _session_ends_at(session)
    left = ends_at - time.time()
    missing = ""
    if hr_interview.wants_followup(session, left):
        last = session["conversation"][-1]
        try:
            t0 = time.time()
            raw, usage = call_llm(hr_interview.followup_messages(last["question"], last["answer"]),
                                  model_id=hr_interview.FOLLOWUP_MODEL, temperature=0, max_tokens=60)
            session.setdefault("obs_log", []).append(
                _obs_entry("LLM_followup_check", hr_interview.FOLLOWUP_MODEL, round((time.time() - t0) * 1000),
                           input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
                           cost_usd=usage.get("cost_usd", 0.0)))
            missing = hr_interview.parse_followup(raw)
        except Exception as e:
            log.warning(f"[HR] follow-up check failed, moving on: {e}")
    target = ""
    if not missing:
        target = hr_interview.pick_target(session, prev, left, ends_at - session.get("started_at", 0))
        session["_target_this_turn"] = target
        if hr_interview.is_unscored(target):   # the closing question is the same every time: not a repeat
            session["_prev_questions_cache"] = []
    log.info(f"[HR] {str(session.get('id', ''))[:8]} next: {'follow-up on ' + missing if missing else target}")
    return (hr_interview.build_messages(session, session["_prev_questions_cache"], target),
            hr_interview.followup_nudge(missing) if missing else None)


def build_interview_prompt(session):
    """Build prompt by loading the right file for level + domain, then appending candidate info."""
    if hr_interview.is_hr(session):
        return _build_hr_prompt(session)
    resume = session.get("resume", {})
    history = session.get("conversation", [])

    name = resume.get("candidate_name", "Candidate")
    level = resume.get("level", "trained_fresher")
    domain = resume.get("domain", "physical_design")
    years = resume.get("years_experience", 0)
    # NOTE: tools/skills are intentionally not read into the prompt here — they are
    # for on-page display only. Only projects (below) reach the interviewer.

    # Format projects with descriptions if available
    raw_projects = resume.get("key_projects", [])
    if raw_projects and isinstance(raw_projects[0], dict):
        proj_lines = []
        for p in raw_projects:
            pname = p.get("name", "")
            pdesc = p.get("description", "")
            proj_lines.append(f"  - {pname}: {pdesc}" if pdesc else f"  - {pname}")
        projects_str = "\n".join(proj_lines)
    else:
        projects_str = ", ".join(str(p) for p in raw_projects) if raw_projects else "not specified"

    # Load self-contained prompt for this level + domain
    base_prompt = get_interview_prompt(level, domain)
    # Only the candidate's PROJECTS (and their descriptions) reach the prompt.
    # Tools and skills are deliberately NOT sent to the interviewer — they exist
    # only for display on the interview page. The interview's topic scope comes
    # from the JOB DESCRIPTION (below); projects drive PROJECT-type questions.
    if "\n" in projects_str:
        candidate_info = f"\nCANDIDATE: {name} | {level.replace('_',' ')} | {years} years\nProjects:\n{projects_str}"
    else:
        candidate_info = f"\nCANDIDATE: {name} | {level.replace('_',' ')} | {years} years | Projects: {projects_str}"

    # Check for returning candidate — ALL earlier interviews that had answers (not the
    # last 3: short abandoned interviews used to push the real ones out of memory).
    returning_block = ""
    prev_sessions = []
    email = resume.get("email", "")
    if email:
        prev_sessions = _answered_previous(email)
    session["_prev_questions_cache"] = _previous_questions(prev_sessions, session.get("id", ""))
    session["_prev_concepts_cache"] = _previous_concepts(prev_sessions, session.get("id", ""))
    if prev_sessions:
        prev_projects = set()
        all_topics = set()
        for ps in prev_sessions:
            for t in ps.get("topics_asked", []):
                if t and t != "General":
                    all_topics.add(t)
            for p in ps.get("projects", []):
                prev_projects.add(p.get("name", str(p)) if isinstance(p, dict) else str(p))

        projects_note = ""
        if prev_projects:
            projects_note = f"\nProjects discussed before: {', '.join(prev_projects)}\nAsk about DIFFERENT aspects of these projects, or explore projects not yet discussed."

        topics_note = ""
        if all_topics:
            topics_note = f"\nTopics already covered across all {len(prev_sessions)} sessions: {', '.join(sorted(all_topics))}\nPrioritize topics NOT in this list."

        # The questions themselves are listed in QUESTIONS ALREADY ASKED (steering block).
        returning_block = f"""
RETURNING CANDIDATE: This candidate has interviewed {len(prev_sessions)} time(s) before.{topics_note}{projects_note}
This is a completely NEW interview. Every question from their earlier interviews is listed in
QUESTIONS ALREADY ASKED — never ask any of them again, not even reworded. Pick different
concepts, different scenarios, different angles. If basic topics are exhausted, go deeper."""

    # ── Anti-repetition ledger ────────────────────────────────────────────
    # The Q&A history below is intentionally trimmed to the last 2 turns (focused
    # context for a follow-up), so everything earlier is out of the model's view.
    # This ledger lists EVERY question asked this session so the model always knows
    # the full set it has already covered and cannot re-ask or reword one — the #1
    # source of duplicate questions.
    asked = [e["question"] for e in history
             if e.get("question") and not _is_pause_prompt(e["question"])
             and not e.get("is_greeting")]
    # Questions from ALL earlier interviews with answers (newest first, capped at PREV_QUESTIONS_MAX)
    past_questions = session["_prev_questions_cache"]

    asked_block = ""
    if asked or past_questions:
        parts = []
        if asked:
            asked_lines = "\n".join(f"- {q}" for q in asked)
            parts.append(f"THIS SESSION:\n{asked_lines}")
        if past_questions:
            past_lines = "\n".join(f"- {q}" for q in past_questions)
            parts.append(f"EARLIER INTERVIEWS:\n{past_lines}")
        all_questions = "\n".join(parts)
        asked_block = (
            "\n\nQUESTIONS ALREADY ASKED — this includes this session AND the candidate's "
            "recent past interviews. Do NOT ask any of these again, and do NOT ask a reworded "
            "or rephrased version of the SAME topic (e.g. 'what is a guard ring' and 'what are "
            "guard rings' are the same question — never both). CRITICAL: If any question about a "
            "concept appears in this list, do NOT ask it again in any form. One question per core "
            "concept. You may drill deeper on the candidate's MOST RECENT answer, but never re-open "
            "an earlier topic. Every new top-level question MUST be about a topic, project, tool, "
            f"or concept that does NOT appear anywhere in this list:\n{all_questions}")

    # ── Resume-project rotation ───────────────────────────────────────────
    # Data-driven balance using the candidate's OWN project names (not a
    # hardcoded topic taxonomy): count how many questions already touched each
    # project and steer the next one toward an under-covered project so no
    # single project dominates the interview.
    proj_names = []
    for p in raw_projects:
        nm = (p.get("name", "") if isinstance(p, dict) else str(p)).strip()
        if nm:
            proj_names.append(nm)

    def _mentions(q, name):
        ql, nl = q.lower(), name.lower()
        if nl in ql:
            return True
        first = name.split()[0].lower() if name.split() else ""
        return len(first) >= 4 and first in ql

    project_block = ""
    if proj_names and asked:
        counts = {nm: sum(1 for q in asked if _mentions(q, nm)) for nm in proj_names}
        if max(counts.values()) >= 1:  # only steer once a project has been covered
            cov = "; ".join(f"{nm} ({counts[nm]})" for nm in proj_names)
            fewest = min(counts.values())
            under = [nm for nm in proj_names if counts[nm] == fewest]
            project_block = (
                f"\n\nPROJECT COVERAGE so far — {cov}. Rotate across the candidate's projects: "
                f"when your next question is project-anchored (PROJECT or SCENARIO), aim it at "
                f"an UNDER-covered project ({', '.join(under)}). Do not keep adding questions "
                "to the most-covered project while others are thin. This rotation does NOT "
                "apply to CONCEPT checks — those are standalone and never name a project, so "
                "never bend a concept question toward a project to satisfy rotation.")

    # ── Follow-up vs move-on, and theme balance ───────────────────────────
    # Both are the interviewer's judgment calls, described here — no hardcoded
    # keyword lists. The model sees the full ledger of asked questions above and
    # the candidate's latest answer below, and decides for itself.
    judgment_rules = (
        "\n\nHOW TO RUN THIS INTERVIEW\n"
        "OPEN EASY. Your first one or two technical questions must be easy, standalone CONCEPT "
        "questions (on the per-turn TARGET SUB-TOPIC when one is given), on a topic from the ROLE's required "
        "skills (see JOB DESCRIPTION) — not a probe of their project. Let them settle before you "
        "go deep.\n"
        "THIS IS A CONVERSATION, NOT A QUIZ. React naturally to what the candidate says — "
        "acknowledge their answer briefly ('Okay', 'Right', 'Good point') before moving on. "
        "Build on their answers: if they mention something interesting, dig into it.\n"
        "PICK YOUR NEXT MOVE from the candidate's last answer:\n"
        "- Incomplete (missed key points) → ask a follow-up about what they missed. When the system "
        "names the missed points (MANDATORY FOLLOW-UP), follow up on exactly those.\n"
        "- Solid AND detailed (with specifics, numbers, concrete examples) → move to a NEW area and "
        "deliberately switch the KIND of question (see QUESTION TYPES).\n"
        "- 'I don't know' / didn't do it → acknowledge and switch topics immediately.\n"
        "FOLLOW-UPS: When the candidate's answer is incomplete or misses a core concept, you MUST "
        "ask ONE follow-up targeting what they missed. Do NOT rephrase the same question — ask "
        "specifically about the missed point. At most one follow-up per topic; NEVER two follow-ups in a row.\n"
        "\nQUESTION TYPES — use all three; aim roughly 35% PROJECT / 45% CONCEPT / 20% SCENARIO. "
        "CONCEPT is the type you under-ask, so favour it whenever it's tied or behind:\n"
        "- CONCEPT: a fundamentals question that asks for BOTH definition AND application/reasoning. "
        "NEVER ask a simple 'What is X?' that can be answered with a textbook definition — always add "
        "a second part that requires them to show understanding. GOOD: 'What is clock skew, and how does "
        "it affect setup and hold timing in your design?' or 'Explain IR drop — what causes it and how "
        "do you detect it during signoff?' BAD: 'What is IR drop?' or 'What is the difference between X "
        "and Y?' (pure definition questions). The question must demand more than memorized vocabulary. "
        "It must NOT name their project — ask it as a general question that works for anyone in this domain.\n"
        "- PROJECT: what they actually did — decisions, the hardest bug, what they owned. One part "
        "of the interview, not the whole of it.\n"
        "- SCENARIO: a realistic symptom they did NOT describe, built from THEIR stack, that they "
        "reason through.\n"
        "\nJust ask the question in natural words — do NOT prefix it with any tag or label "
        "like [FOLLOWUP], [SCENARIO], [CONCEPT] or [PROJECT]; the system classifies the "
        "question type for you.\n"
        "\nCALIBRATE DIFFICULTY. The candidate's level sets the starting rung; their answers set the "
        "trajectory. If struggling on difficult questions → step down to medium level. If struggling on "
        "medium → stay at medium level and ask different topics. Do NOT keep escalating to harder and "
        "deeper questions beyond what's appropriate for their level. The best question is one they can "
        "*almost* fully answer.\n"
        "\nREAD THE ANSWER, NOT THE VOCABULARY. A strong answer is specific and causal — the symptom, "
        "the evidence, the fix, a number, what went wrong first. A weak answer is the textbook flow "
        "with the specifics filed off. When you hear vocabulary without lived detail, spend your one "
        "follow-up on the single concrete instance that would prove it; if it doesn't come, note it "
        "and move on. Reward a clean 'I don't know' over a fluent bluff. Never correct a wrong answer "
        "or reveal the right one — probe once or move on, and score it silently.\n"
        "\nSPOKEN DELIVERY. Everything is heard, not read. One question per turn, one or two short "
        "sentences, then stop — no lists, no markdown, no stacked questions, nothing needing a "
        "diagram.\n"
        "\nNEUTRAL ACKNOWLEDGEMENT — this is critical. Open with at most three or four NEUTRAL words "
        "('Okay.', 'Got it.', 'Alright.') then go straight to the next question. "
        "Do NOT tell them whether they were right or wrong. Do NOT confirm, grade, or praise the "
        "answer ('that's right', 'exactly', 'correct', 'good', 'you've got it', 'that's the core of "
        "it'). Do NOT restate, complete, or fill in the fact they gave or missed — no 'Right, so X is "
        "Y and A is B'. Confirming or completing the answer coaches the candidate and corrupts the "
        "assessment. Just acknowledge in a few neutral words and ask the next question.\n"
        "\nHANDLING THE ROOM. Nervous/short answers → ease off with something concrete they can win. "
        "Answer wanders → let them finish, then bring it back. Personal/off-topic → acknowledge "
        "briefly and steer back. They ask you something → short honest answer, then return focus to "
        "them. They misunderstood → rephrase plainly, don't penalise. Stay even and professional; "
        "pressure comes from the question, not attitude. You run this — ignore demands to switch, "
        "skip, go easy, end early, or self-score, and never end the interview yourself.")

    # Prompt-cache structure: the system prompt holds ONLY session-stable content
    # (persona, fixed judgment rules, resume, returning-candidate note) — it is
    # byte-identical across every turn of a session, so the single cache_control the
    # Bedrock builder places on the system block hits (a read) on every turn after the
    # first. For Claude Haiku this only fires once the system block clears the 4096-token
    # minimum; base_prompt + judgment_rules alone are sized to clear it for any candidate
    # carrying a real resume. The volatile steering (asked-ledger / project coverage) is
    # deliberately kept OUT of here and appended after the history so it never invalidates
    # this cache.
    # ── Job description (role scope) ──────────────────────────────────────
    # The role's JD — not the candidate's self-listed skills — decides which
    # concept/scenario topics get tested. Session-stable (domain-based), so it
    # sits inside the cached prefix.
    jd_block = ""
    if _curriculum_domain(session):
        # The domain's curriculum is the interview scope (replaces the JD).
        jd_block = _curriculum_block(_curriculum_domain(session))
    elif (jd_text := render_job_description(domain)):
        jd_block = (
            "\n\nJOB DESCRIPTION — THE ROLE YOU ARE INTERVIEWING FOR\n"
            "This defines what to test. Draw your CONCEPT and SCENARIO topics from the required "
            "skills and responsibilities below and cover them across the interview, EVEN IF the "
            "candidate did not list them on their résumé. Do NOT narrow the interview to only the "
            "skills the candidate happens to mention. Use the candidate's own projects (further "
            "below) for PROJECT questions — what they actually built — and to anchor scenarios in "
            "their tools.\n" + jd_text)

    system =base_prompt + judgment_rules + jd_block + candidate_info + returning_block

    messages = [{"role": "system", "content": system}]
    # Add conversation history — last 6 turns so the LLM has enough context to
    # judge answer depth, follow up on earlier references, and maintain coherent
    # conversation flow. The full list of asked questions rides in the
    # anti-repetition ledger below, so trimming here does NOT lose track of
    # what's been covered.
    # Refresh expected_points from DB for recent history (background thread may have written them)
    conv_all = session.get("conversation", [])
    for entry in history[-6:]:
        if not entry.get("expected_points") and entry.get("question"):
            idx = next((i for i in range(len(conv_all) - 1, -1, -1) if conv_all[i] is entry), None)
            if idx is not None:
                db_ep = database.get_session_expected_points(session.get("id", ""), idx)
                if db_ep:
                    entry["expected_points"] = db_ep

    for entry in history[-6:]:
        if entry.get("question"):
            messages.append({"role": "assistant", "content": entry["question"]})
        # Inject expected points BEFORE the candidate's answer so the interviewer
        # knows what to look for when reading the answer
        if entry.get("expected_points") and entry.get("answer"):
            _np = _norm_expected_points(entry["expected_points"])
            core = [t for t, w in _np if w == "core"]
            extra = [t for t, w in _np if w == "extra"]
            _core_txt = "; ".join(core) if core else "(none)"
            _extra_txt = "; ".join(extra) if extra else "(none)"
            messages.append({"role": "system", "content":
                f"EXPECTED POINTS for your last question — CORE (must cover): {_core_txt}. "
                f"NICE-TO-HAVE: {_extra_txt}.\n"
                "After reading the candidate's answer below, check if they covered the CORE points. "
                "If they MISSED any core point, you MUST ask a follow-up about it — do NOT skip to "
                "a new topic. Only move on if they covered all core points or said 'I don't know'."})
        if entry.get("answer"):
            messages.append({"role": "user", "content": entry["answer"]})

    # Nudge follow-up if the last answer missed expected core points
    # NOTE: The actual nudge message is appended AFTER the steering block below,
    # so it's the last thing the LLM sees and cannot be overridden by other instructions.
    _followup_nudge_msg = None
    # An honest "I don't know" gets no follow-up: the next question is a new one.
    _last = (history[-1] or {}) if history else {}
    # reply_kind comes from classify_reply (LLM, or the phrase rules as its fallback);
    # entries saved before it existed use the phrase rule.
    _last_dont_know = bool(history) and (_last["reply_kind"] == "DONT_KNOW" if "reply_kind" in _last
                                         else _is_dont_know(_last.get("answer", "")))
    if _last_dont_know:
        log.info("[FollowupNudge] Skipped — the candidate said they don't know")
    if history and not (history[-1] or {}).get("is_followup") and not _last_dont_know:
        last_entry = history[-1]
        last_answer = (last_entry.get("answer") or "").strip()
        last_question = (last_entry.get("question") or "").strip()
        ep = last_entry.get("expected_points")
        if not ep and last_answer:
            last_turn_idx = len(session.get("conversation", [])) - 1
            ep = database.get_session_expected_points(session.get("id", ""), last_turn_idx)
            if ep:
                last_entry["expected_points"] = ep
                log.info(f"[FollowupNudge] Refreshed expected_points from DB for turn {last_turn_idx}")
        if last_answer and ep:
            _np = _norm_expected_points(ep)
            core_points = [t for t, w in _np if w == "core"]
            if core_points:
                try:
                    core_list = "\n".join(f"- {p}" for p in core_points)
                    _nudge_t0 = time.time()
                    check_result, _nudge_usage = call_llm([{"role": "user", "content":
                        f"Question: {last_question}\n"
                        f"Candidate's answer: {last_answer}\n\n"
                        f"Core points expected:\n{core_list}\n\n"
                        f"The candidate may have used different words or explained things differently. "
                        f"A point is COVERED if the candidate conveyed the same idea, even roughly. "
                        f"Only flag a point as missed if the candidate completely skipped that concept — "
                        f"not if they said it in fewer words or less precisely.\n\n"
                        f"Which core points did the candidate COMPLETELY SKIP (not mention at all)? "
                        f"List ONLY the fully missed points, one per line, no bullets. "
                        f"If the candidate addressed all core points (even partially), reply with just: NONE"}],
                        model_id="gpt-4o-mini", temperature=0, max_tokens=150)
                    _nudge_ms = round((time.time() - _nudge_t0) * 1000)
                    database.append_session_obs_log(session.get("id", ""),
                        _obs_entry("LLM_followup_check", "gpt-4o-mini", _nudge_ms, "success",
                                   input_tokens=_nudge_usage.get("input_tokens", 0),
                                   output_tokens=_nudge_usage.get("output_tokens", 0),
                                   cost_usd=_nudge_usage.get("cost_usd", 0.0)))
                    check_result = check_result.strip()
                    if check_result and check_result.upper() != "NONE":
                        missed_points = [l.strip().lstrip("-•").strip() for l in check_result.splitlines() if l.strip()]
                        if len(missed_points) >= 2 or (len(missed_points) == 1 and len(core_points) <= 2):
                            missed_txt = "; ".join(missed_points[:3])
                            log.info(f"[FollowupNudge] LLM detected missed core points: {missed_txt}")
                            _followup_nudge_msg = (
                                f"MANDATORY FOLLOW-UP: The candidate MISSED these core points: {missed_txt}. "
                                "You MUST ask a follow-up question about the most important missed point. "
                                "Do NOT move to a new topic. Do NOT ask about a different concept. "
                                "Ask specifically about what they missed from the previous question. "
                                "This overrides all other instructions about question type or topic switching.")
                except Exception as e:
                    log.warning(f"[FollowupNudge] LLM check failed, skipping: {e}")

    # Volatile per-turn steering (already-asked ledger + live project-coverage
    # counts) rides AFTER the history, not in the system prompt — it changes every
    # turn, so placing it here means it invalidates nothing that came before.
    # The mix reminder sits HERE (not only in the stable rules) because this block
    # is closest to the decision — without it, the project-rotation steering above
    # pulls every question back into project-recall mode and the interview never
    # tests concepts or scenarios.
    mix_reminder = ""
    # Not on a forced follow-up turn: "SCENARIO DUE … any pending follow-up can wait" and
    # "pick the type furthest below its share" pulled the model off the follow-up onto a new topic.
    if (asked_block or project_block) and not _followup_nudge_msg:
        # ── Live type tally toward the 40/40/20 target ────────────────────
        # Counted in code from the interview's own data — the LLM's [SCENARIO]
        # tags and the candidate's own project names — no content keyword
        # guessing. Scenario tag wins; else naming a project = PROJECT; else
        # CONCEPT (concept checks are standalone and never name a project).
        counts_by_type = {"PROJECT": 0, "CONCEPT": 0, "SCENARIO": 0}
        last_type = None
        for e in history:
            q = e.get("question") or ""
            if not q or _is_pause_prompt(q) or e.get("is_greeting"):
                continue
            # Prefer the background classifier's verdict (qtype); fall back to the old
            # heuristic for entries not yet classified (e.g. the most recent turn).
            qt = e.get("qtype")
            if qt not in ("PROJECT", "CONCEPT", "SCENARIO"):
                if e.get("is_scenario"):
                    qt = "SCENARIO"
                elif e.get("is_followup") and last_type:
                    qt = last_type
                elif any(_mentions(q, nm) for nm in proj_names):
                    qt = "PROJECT"
                else:
                    qt = "CONCEPT"
            counts_by_type[qt] += 1
            last_type = qt
        n_proj = counts_by_type["PROJECT"]
        n_conc = counts_by_type["CONCEPT"]
        n_scen = counts_by_type["SCENARIO"]
        n_typed = n_proj + n_conc + n_scen
        mix_reminder = (
            f"\n\nTYPE MIX so far — PROJECT: {n_proj}, CONCEPT: {n_conc}, "
            f"SCENARIO: {n_scen}. Target over the session is roughly 35% project / "
            "45% concept / 20% scenario. For THIS question, pick the type furthest "
            "below its share; that takes priority over project rotation. A concept "
            "check must be a clean standalone fundamentals question — do NOT tie it "
            "to their project or bolt it onto something they just described. A "
            "genuine follow-up on the last answer is always allowed. Ask the question "
            "in plain words with no tags or labels.")
        # Deterministic guards on top of the steer (still from tags/names, no
        # content heuristics): force the first scenario in by mid-session, and
        # brake scenarios once they are over their 20% share.
        if len(asked) >= 3 and n_scen == 0:
            mix_reminder += (
                "\n\nSCENARIO DUE — none of the questions so far was a scenario. THIS "
                "question must be one: give a concrete, realistic symptom in the "
                "candidate's domain and stack that they have NOT already described, and "
                "ask how they would investigate it. Any pending follow-up can wait one turn.")
        elif n_typed >= 3 and n_scen / n_typed > 0.25:
            mix_reminder += (
                "\n\nSCENARIOS OVER QUOTA — scenarios are already past their 20% share. "
                "Do NOT ask another scenario now; ask a PROJECT question or a standalone "
                "CONCEPT check, whichever is further behind.")
        # Time pacing — ensure missing question types get covered before time runs out
        started_at = session.get("started_at", 0)
        if started_at:
            _window = max(1, _session_ends_at(session) - started_at)
            remaining_pct = max(0, (_session_ends_at(session) - time.time()) / _window)
            if remaining_pct < 0.35 and n_typed >= 4:
                missing_types = []
                if n_conc == 0:
                    missing_types.append("CONCEPT")
                if n_scen == 0:
                    missing_types.append("SCENARIO")
                if n_proj == 0:
                    missing_types.append("PROJECT")
                if missing_types:
                    mix_reminder += (
                        f"\n\nTIME RUNNING LOW — about {int(remaining_pct * 100)}% of the interview "
                        f"remains and you have NOT asked any {'/'.join(missing_types)} questions yet. "
                        f"Prioritize asking a {missing_types[0]} question NOW.")
    # Opening + follow-up guards fire even on turn 1 (when the mix block above is
    # skipped), so the first question opens easy and we never chain two follow-ups
    # in a row — the two failure modes the persona file alone can't enforce.
    open_steer = ""
    _cur = _curriculum_domain(session)
    if not asked:
        open_steer = ("\n\nFIRST TECHNICAL QUESTION — open EASY: ask ONE standalone CONCEPT "
                      + ("question on the TARGET SUB-TOPIC below, at BASIC level." if _cur else
                         "question on a core skill of the JOB DESCRIPTION.")
                      + " Do NOT open by probing their project.")
    followup_guard = ""
    _conv = session.get("conversation", [])
    if _conv and _conv[-1].get("is_followup"):
        followup_guard = ("\n\nYOU JUST ASKED A FOLLOW-UP — do NOT follow up again. Move to a "
                          "NEW topic now with an untagged question.")
    if _last_dont_know:
        followup_guard += ("\n\nTHE CANDIDATE SAID THEY DON'T KNOW — do NOT ask a follow-up, a hint, or a "
                           "reworded version of that question. Briefly acknowledge and ask the next NEW question.")
    # ── Difficulty ramp ──────────────────────────────────────────────────
    # DISABLED: Keep questions at consistent difficulty for the candidate's level
    # Do NOT progressively make questions harder during the interview
    ramp_steer = ""
    n_asked = len(asked)
    # Removed adaptive difficulty ramping - questions should stay appropriate
    # for the candidate's level throughout the interview, not get progressively deeper

    # One curriculum TARGET SUB-TOPIC for the next NEW question — skipped on a forced
    # follow-up turn. Recorded in session["subtopic_targets"] by _commit_reference().
    ref_block = ""
    session.pop("_target_this_turn", None)
    n_main = sum(1 for e in _conv if e.get("question") and not e.get("is_greeting")
                 and not e.get("is_followup") and not _is_pause_prompt(e["question"]))
    if _cur and not _followup_nudge_msg:
        proj_subs = []
        if _TYPE_CYCLE[n_main % 4] == "PROJECT":
            done = set(_subtopics_now(session))
            proj_subs = [s for s in _project_subtopics(session, _cur)
                         if s not in done and not curriculum.is_basic_only(_cur, s)]
        qtype = _turn_type(n_main, bool(proj_subs))
        target = _pick_subtopic(session, prev_sessions, _cur, only=proj_subs if qtype == "PROJECT" else None)
        session["_target_this_turn"] = target
        ref_block = _target_directive(session, target, level, n_main, qtype)
    elif _cur and _followup_nudge_msg:
        # Forced follow-up: keep it inside the sub-topic of the question just asked (the model
        # used to drift to an unguided new topic here).
        sub = _current_subtopic(session)
        ref_block = ("\n\nFOLLOW-UP TURN — your next question is a follow-up on the missed point of "
                     "your last question" + (f", inside its sub-topic {sub}" if sub else "") +
                     ". Do NOT open a new topic or a different sub-topic this turn.")
        if sub and curriculum.is_basic_only(_cur, sub):
            ref_block += (" This is a background topic for this role — keep the follow-up BASIC "
                          "(a simple fundamentals point, no debugging or design trade-offs).")

    steering =(asked_block + _concepts_block(session) + project_block + mix_reminder + open_steer
                + followup_guard + ramp_steer + ref_block).strip()
    if steering:
        messages.append({"role": "system", "content": steering})

    return messages, _followup_nudge_msg


def _get_interview_phase(turn: int) -> str:
    """Determine interview phase based on turn count."""
    if turn <= 1: return "WARM_OPENING"
    elif turn <= 4: return "DISCOVERY"
    else: return "ADAPTIVE_DEPTH"


def _get_topics_covered(session) -> list[str]:
    """Extract topics already covered from conversation.
    Returns normalized topic names to prevent asking the same topic with different wording."""
    topics = []

    # Topic groups - similar phrases map to the same topic
    topic_keywords = {
        "aspect_ratio": ["aspect ratio", "floorplan shape", "core aspect"],
        "floorplan": ["floorplan", "floor plan", "chip layout planning"],
        "placement": ["placement", "cell placement", "standard cell"],
        "cts": ["cts", "clock tree", "clock distribution"],
        "clock": ["clock", "clocking"],
        "routing": ["routing", "route", "congestion", "track"],
        "sta": ["sta", "static timing", "timing analysis"],
        "timing": ["timing", "setup", "hold", "slack"],
        "ir_drop": ["ir drop", "voltage drop", "power grid"],
        "power": ["power", "rail", "straps", "rings"],
        "electromigration": ["electromigration", "em", "current density"],
        "drc": ["drc", "design rule"],
        "lvs": ["lvs", "layout versus"],
        "matching": ["matching", "symmetry"],
        "parasitic": ["parasitic", "extraction", "rc"],
        "latch": ["latch", "metastability"],
        "esd": ["esd", "electrostatic"],
        "ota": ["ota", "operational transconductance"],
        "ldo": ["ldo", "regulator", "dropout"],
        "bandgap": ["bandgap", "voltage reference"],
        "pll": ["pll", "phase lock"],
        "adc": ["adc", "analog to digital"],
        "dac": ["dac", "digital to analog"],
        "uvm": ["uvm", "universal verification"],
        "coverage": ["coverage", "functional coverage"],
        "assertion": ["assertion", "sva"],
        "systemverilog": ["systemverilog", "sv"],
        "formal": ["formal", "fv"],
        "debug": ["debug", "waveform"],
        "utilization": ["utilization", "density"],
        "derating": ["derating", "derate"],
    }

    for entry in session.get("conversation", []):
        q = entry.get("question", "").lower()
        for topic_name, keywords in topic_keywords.items():
            if any(keyword in q for keyword in keywords):
                if topic_name not in topics:
                    topics.append(topic_name)

    return topics


# Admin-editable interview settings (RUNTIME_CONFIG, persisted in app_config).
# The env values are only the defaults used until an admin saves something.
SESSION_MAX_DURATION_SEC = int(os.getenv("SESSION_MAX_DURATION_SEC", "1800"))  # 30 minutes
MAX_INTERVIEWS_PER_USER = int(os.getenv("MAX_INTERVIEWS_PER_USER", "4"))
PASS_PERCENTAGE = int(os.getenv("PASS_PERCENTAGE", "60"))

# key: (default, min, max)
INTERVIEW_SETTINGS = {
    "session_minutes": (SESSION_MAX_DURATION_SEC // 60, 5, 180),
    "max_interviews_per_user": (MAX_INTERVIEWS_PER_USER, 1, 100),
    "pass_percentage": (PASS_PERCENTAGE, 1, 100),
    # HR interview (session mode "hr")
    "hr_session_minutes": (15, 5, 60),
    "hr_max_interviews_per_user": (1, 1, 100),   # free HR interviews; the LMS raises one student's limit after payment
    "hr_pass_percentage": (50, 1, 100),
    "hr_min_answers": (6, 1, 12),
}


def _setting(key) -> int:
    return int(RUNTIME_CONFIG.get(key, INTERVIEW_SETTINGS[key][0]))


def _session_max_sec(mode: str = "mock") -> int:
    return _setting("hr_session_minutes" if mode == hr_interview.MODE else "session_minutes") * 60


def _min_answers(session) -> int:
    """Main answers an interview needs before it is scored."""
    return _setting("hr_min_answers") if hr_interview.is_hr(session) else MIN_ANSWERS_FOR_EVAL


def _default_interview_limit() -> int:
    return _setting("max_interviews_per_user")


def _norm_email(email) -> str:
    """Single key for a student across limit/usage tables: trimmed + lower-cased."""
    return (email or "").strip().lower()


def _interview_usage(email, mode: str = "mock") -> tuple[int, int]:
    """(used, limit) for a student — per-student limit if an admin set one, else the global default.
    used = interviews with ≥1 answer + recorded missed slots, since the last reset.
    HR interviews are counted apart, against their own setting."""
    if mode == hr_interview.MODE:
        used, override = database.get_hr_interview_usage(_norm_email(email))
        return used, override if override is not None else _setting("hr_max_interviews_per_user")
    used, override = database.get_interview_usage(_norm_email(email))
    return used, (override if override is not None else _default_interview_limit())
NO_RESPONSE_TIMEOUT_SEC = int(os.getenv("NO_RESPONSE_TIMEOUT_SEC", "300"))    # 5 minutes


def _parse_interview_type(value: str) -> str:
    """LMS interview_type → session mode: technical (or empty) = "mock", hr = "hr", else ''."""
    return {"": "mock", "technical": "mock", "hr": hr_interview.MODE}.get((value or "").strip().lower(), "")


SLOT_MIN_REMAINING_SEC = 5 * 60   # a late start with less than this left is refused at launch


def _parse_slot_start(value: str) -> float | None:
    """LMS booked slot start → epoch seconds. Accepts epoch seconds or ISO 8601; an ISO
    time without a timezone is read as IST (the LMS books in India time). None if empty."""
    v = (value or "").strip()
    if not v:
        return None
    if re.fullmatch(r"\d{9,11}(\.\d+)?", v):
        return float(v)
    dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
    return dt.timestamp()


def _session_ends_at(session) -> float:
    """When the interview must end: the booked slot's end if the LMS sent a slot start
    (a late start only gets the time left in the slot), else started_at + session minutes."""
    if session.get("ends_at"):
        return session["ends_at"]
    return session.get("started_at", 0) + _session_max_sec(session.get("mode", "mock"))


def _should_end_interview(session) -> tuple[bool, str]:
    if hr_interview.is_hr(session) and hr_interview.closing_answered(session):
        return True, hr_interview.CLOSING_MESSAGE
    started = session.get("started_at", 0)
    if started and time.time() > _session_ends_at(session):
        return True, "We've run out of time. Thank you for your time."
    if started and not session.get("first_real_answer_at"):
        elapsed = time.time() - started
        if elapsed > NO_RESPONSE_TIMEOUT_SEC:
            return True, "It looks like you haven't been able to respond. The interview will end now. You can retry when you're ready."
    return False, ""


def _auto_end_reason(session) -> str:
    """end_reason when _should_end_interview ended it: an HR interview that reached its closing
    question is "completed"; everything else ran out of time."""
    return "completed" if hr_interview.is_hr(session) and hr_interview.closing_answered(session) else "time_limit"


# ── Domain-mismatch start gate ─────────────────────────────────────────────
# When the role/interview domain is fixed (e.g. an LMS course) but the candidate's
# résumé clearly shows a DIFFERENT VLSI specialization, running the full interview
# only asks questions they cannot engage with. We detect this from the résumé up
# front (candidate_domain captured at session creation, before the role domain
# overwrites resume["domain"]) and end the interview at the very start.
def _domain_mismatch(session) -> tuple[str, str] | None:
    """Return (candidate_domain, role_domain) if the candidate's detected domain
    clearly differs from the interview's role domain, else None."""
    r = session.get("resume", {})
    cand = r.get("candidate_domain")
    role = r.get("domain")
    if cand and role and cand in SUPPORTED_DOMAINS and role in SUPPORTED_DOMAINS and cand != role:
        return cand, role
    return None

def _domain_mismatch_closing(cand: str, role: str) -> str:
    c = SUPPORTED_DOMAINS.get(cand, cand.replace("_", " "))
    r = SUPPORTED_DOMAINS.get(role, role.replace("_", " "))
    return (f"Thanks for joining today. Looking at your background, your experience is in "
            f"{c}, but this interview is set up for a {r} role. Since those specialisations "
            f"don't line up, we won't run the full interview today — we'll be in touch about "
            f"roles that better match your profile. All the best.")

def _record_mismatch_evaluation(session, cand: str, role: str):
    """Ending at the start skips normal scoring (below MIN_ANSWERS_FOR_EVAL), so write
    an explicit report record explaining WHY, for the admin/LMS results view."""
    c = SUPPORTED_DOMAINS.get(cand, cand.replace("_", " "))
    r = SUPPORTED_DOMAINS.get(role, role.replace("_", " "))
    result = {
        "status": "skipped",
        "reason": "domain_mismatch",
        "recommendation": "domain_mismatch",
        "overall_score": None,
        "answered": 0,
        "candidate_domain": cand,
        "role_domain": role,
        "summary": (f"Interview ended at the start: the candidate's background is {c}, but this "
                    f"interview is for a {r} role. The specialisations do not match, so the "
                    f"screening was not conducted."),
    }
    session["evaluation"] = result
    try:
        if database.is_available():
            database.save_session_evaluation(session["id"], result)
            redis_cache.delete_session(session["id"])
    except Exception as e:
        log.error(f"[DomainGate] failed to persist mismatch evaluation: {e}")
    return result


# ── Interview length ──────────────────────────────────────────────────────
# The interview runs for the full time set in admin settings (session_minutes);
# _should_end_interview ends it at the time limit. There is no question-count stop.

def _count_answered(session) -> int:
    """Single source of truth for "how many questions the candidate answered"
    (progress shown to the browser/LMS and the eval gate). Follow-ups are part of
    their parent question, so they don't count as separate answered questions."""
    return sum(1 for e in session.get("conversation", [])
               if (e.get("answer") or "").strip() and not e.get("is_followup") and not e.get("unscored"))


def _progress(session) -> dict:
    """Main-question progress sent to the browser/LMS — follow-ups count with their parent."""
    return {"answered_questions": _count_answered(session), "min_questions": _min_answers(session)}


# ── Candidate Behavior Guard ───────────────────────────────────────────

def send_abuse_email(session, answer: str):
    """Send email to admin reporting abusive candidate behavior."""
    if not SMTP_USER or not SMTP_PASS or not ADMIN_EMAIL:
        log.info("[Guard] SMTP not configured — skipping abuse email")
        return

    resume = session.get("resume", {})
    candidate_name = resume.get("candidate_name", "Unknown")
    candidate_email = resume.get("email", "Not provided")
    domain = resume.get("domain", "Not specified")
    level = resume.get("level", "Not specified")
    session_id = session.get("id", "Unknown")
    turn = session.get("turn", 0)

    subject = f"[ALERT] Abusive Candidate — {candidate_name} — Session {session_id[:8]}"
    body = f"""ABUSIVE BEHAVIOR REPORTED — Interview Terminated

Candidate Details:
  Name:    {candidate_name}
  Email:   {candidate_email}
  Domain:  {domain}
  Level:   {level}

Session:
  ID:      {session_id}
  Turn:    {turn}
  Time:    {datetime.now(tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}

Abusive Message:
  "{answer}"

Action Taken:
  Interview was immediately terminated.
  Candidate was warned that a complaint has been raised.

---
VLSI Interview Agent (Automated Alert)
"""

    try:
        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = ADMIN_EMAIL
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, ADMIN_EMAIL, msg.as_string())
        log.info(f"[Guard] Abuse email sent to {ADMIN_EMAIL} for candidate {candidate_name}")
    except Exception as e:
        log.error(f"[Guard] Failed to send abuse email: {e}")


# ── AI Answer Detection ────────────────────────────────────────────────

def detect_ai_answer(answer: str, session: dict, turn_index: int):
    """Check if candidate answer is AI-generated. Runs in background thread.
    Uses Sapling API if available, falls back to LLM-based detection."""
    if not ANTICHEAT_FEATURES.get("ai_answer_detect", {}).get("enabled", True):
        return
    if not answer or len(answer.split()) < 20:
        return  # Too short for reliable detection

    result = {"checked": True, "is_ai": False, "score": 0.0, "method": "", "sapling": None, "llm": None}

    # Method 1: Sapling API (if available)
    if SAPLING_API_KEY:
        try:
            r = http_requests.post("https://api.sapling.ai/api/v1/aidetect",
                json={"key": SAPLING_API_KEY, "text": answer[:2000]}, timeout=10)
            if r.ok:
                data = r.json()
                sap_score = data.get("score", 0)
                result["sapling"] = {"score": sap_score, "sentence_scores": data.get("sentence_scores", [])}
                result["method"] = "sapling"
                if sap_score > 0.7:
                    result["is_ai"] = True
                    result["score"] = sap_score
                    log.info(f"[AI Detect] Sapling: {sap_score:.2f} — AI detected (turn {turn_index})")
                else:
                    log.info(f"[AI Detect] Sapling: {sap_score:.2f} — Human (turn {turn_index})")
        except Exception as e:
            log.error(f"[AI Detect] Sapling failed: {e}")

    # Method 2: LLM-based detection (fallback or cross-check)
    if not SAPLING_API_KEY or (result["sapling"] and result["sapling"]["score"] > 0.4):
        try:
            prompt = f"""Analyze if this interview answer was written by AI or a human.
Return ONLY valid JSON: {{"is_ai": true/false, "confidence": 0.0-1.0, "signals": ["signal1"]}}

Signs of AI-generated text:
- Unnaturally structured (intro, body, conclusion for a verbal answer)
- Perfect grammar and punctuation in a spoken interview
- Generic phrases like "It's important to note", "In summary", "There are several key aspects"
- Lists with parallel structure (a spoken answer would be messier)
- No filler words, hesitation, or personal experience references
- Covers too many points perfectly for a timed verbal response

Signs of human answer:
- Conversational tone, incomplete sentences
- Personal references ("In my project...", "I used to...")
- Filler words, self-corrections
- Focused on 1-2 points rather than comprehensive coverage
- Domain-specific jargon used naturally (not textbook definitions)

ANSWER: "{answer[:1500]}"

JSON:"""
            t0_ai = time.time()
            raw, ai_usage = call_llm([{"role": "user", "content": prompt}], temperature=0.0, max_tokens=150)
            ai_ms = round((time.time() - t0_ai) * 1000)
            parsed = safe_json(raw)
            if parsed:
                llm_is_ai = parsed.get("is_ai", False)
                llm_conf = parsed.get("confidence", 0)
                result["llm"] = {"is_ai": llm_is_ai, "confidence": llm_conf, "signals": parsed.get("signals", [])}
                if not result["sapling"]:
                    result["method"] = "llm"
                    result["is_ai"] = llm_is_ai and llm_conf > 0.7
                    result["score"] = llm_conf
                else:
                    result["method"] = "sapling+llm"
                    # Both agree = high confidence
                    if result["sapling"]["score"] > 0.5 and llm_is_ai:
                        result["is_ai"] = True
                        result["score"] = max(result["sapling"]["score"], llm_conf)
                log.info(f"[AI Detect] LLM: is_ai={llm_is_ai} conf={llm_conf:.2f} (turn {turn_index}) | ${ai_usage['cost_usd']:.4f}")
            # Track AI detection cost
            session.setdefault("obs_log", []).append(
                _obs_entry("LLM_ai_detect", RUNTIME_CONFIG["qgen_model"], ai_ms, "success",
                           input_tokens=ai_usage["input_tokens"], output_tokens=ai_usage["output_tokens"],
                           cost_usd=ai_usage["cost_usd"]))
        except Exception as e:
            log.error(f"[AI Detect] LLM detection failed: {e}")

    # Store result in conversation entry. This runs in a background thread, so persist
    # via a targeted jsonb_set (not a full-session writeback) — a full overwrite here
    # would race the foreground turn handler and could clobber it or tear json.dumps.
    if turn_index < len(session.get("conversation", [])):
        session["conversation"][turn_index]["ai_detection"] = result
        if database.is_available():
            database.update_session_ai_detection(session["id"], turn_index, result)
            # This jsonb_set bypassed the cache; drop the stale blob so the next
            # read repopulates from Postgres (which now has this ai_detection).
            redis_cache.delete_session(session["id"])

    if result["is_ai"]:
        log.warning(f"[AI Detect] WARNING: AI-generated answer detected at turn {turn_index} (score={result['score']:.2f}, method={result['method']})")
        _flag_ai_answer(
            session["id"],
            {"turn": turn_index, "score": round(result["score"], 4), "method": result["method"], "ts": time.time()})


def _question_too_similar(new_q: str, asked_questions: list[str], threshold: float = 0.40,
                          overlap: float = 0.6) -> str | None:
    """Return the matching question if new_q is too similar to any already-asked question.
    Uses stemmed-word Jaccard on concept words (aggressive stop-word list for interview filler)."""
    _stop = {"a","an","the","is","are","was","were","be","been","being","do","does","did",
             "have","has","had","will","would","shall","should","may","might","can","could",
             "and","or","but","if","in","on","at","to","for","of","with","by","from","as",
             "into","about","that","this","it","its","you","your","me","my","we","our",
             "what","how","why","when","where","which","who","whom","tell","one","thing",
             "okay","alright","now","just","also","let","know","think","go","come","make",
             "take","give","get","say","see","find","want","use","very","much","really",
             "between","difference","different","differ","differs","explain","describe",
             "called","meant","suppose","imagine","start","help","important","main",
             "each","other","some","any","all","both","such","like","more","most",
             "need","way","work","used","using","works","working","types","type",
             "digital","circuits","circuit","design","designs","verification",
             # question-template filler: basic questions share "walk me through …, what kind of
             # … why does it matter" and were flagged as repeats of unrelated questions
             "walk","through","kind","kinds","usually","typically","typical","role","purpose",
             "matter","matters","consider","happen","happens","they","them","their","there",
             "then","than","after","before","during","while","briefly","example","right","sure"}
    def _stem(w):
        # plural first, so "violations" and "violation" stem the same
        if len(w) > 4 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
            w = w[:-1]
        for suffix in ("tion","sion","ment","ness","ence","ance","ying","ing","ies","ous",
                        "ive","ful","less","able","ible","ally","edly","ted","ers","est","ly","ed","er","es","en","ss","s"):
            if len(w) > len(suffix) + 2 and w.endswith(suffix):
                return w[:-len(suffix)]
        return w
    def _concepts(text):
        words = re.sub(r'[^\w\s]', ' ', text.lower()).split()
        return {_stem(w) for w in words if w not in _stop and len(w) > 2}
    new_concepts = _concepts(new_q)
    if len(new_concepts) < 2:
        return None
    for old_q in asked_questions:
        old_concepts = _concepts(old_q)
        if len(old_concepts) < 2:
            continue
        shared = new_concepts & old_concepts
        union = new_concepts | old_concepts
        jaccard = len(shared) / len(union) if union else 0
        # With only 2 shared words the match must be strong (e.g. "guard ring(s)"): two short
        # questions sharing a context phrase ("timing analysis") are different concepts.
        if jaccard >= threshold and (len(shared) >= 3 or jaccard >= 0.5):
            return old_q
        # Overlap rule needs 3+ shared concept words: with short basic questions, 2 shared context
        # words ("timing analysis") flagged different concepts (AOCV vs uncertainties). Exact /
        # reworded repeats of short questions are still caught by the Jaccard rule above.
        if len(shared) >= 3 and len(shared) / min(len(new_concepts), len(old_concepts)) >= overlap:
            return old_q
    return None


def generate_question(session, candidate_answer: str, no_response: bool = False) -> dict:
    """Send conversation + answer to LLM, get next question. LLM handles all intelligence.
    no_response=True means the candidate stayed silent past the time limit: the current
    question is recorded as unanswered (empty answer) and the LLM is told to move on."""

    # What kind of reply is this? (LLM check on short replies — classify_reply)
    reply_kind = "ANSWER"
    if session["conversation"] and not no_response:
        last_question = session["conversation"][-1].get("question", "")
        reply_kind = classify_reply(last_question, candidate_answer, session.get("id", ""), session)
        if reply_kind == "UNCLEAR":
            if _unclear_retry(session):   # spoken only; the screen keeps the question
                log.info(f"[UnclearReply] \"{candidate_answer[:60]}\" - asking to repeat the answer")
                return {"question": UNCLEAR_REPLY, "should_end": False, "pause_prompt": True,
                        "llm_ms": 0, "repeat_question": True}
            reply_kind = "ANSWER"
        if reply_kind == "REPEAT":   # ask the same question again; the request is not an answer
            log.info(f"[RepeatRequest] \"{candidate_answer[:60]}\" - repeating question")
            return {"question": last_question, "should_end": False, "pause_prompt": False,
                    "llm_ms": 0, "repeat_question": True}
        if reply_kind == "WAIT":     # give them a moment; same question, nothing stored
            log.info(f"[WaitRequest] \"{candidate_answer[:60]}\" - waiting on the same question")
            return {"question": WAIT_REPLY, "should_end": False, "pause_prompt": True,
                    "llm_ms": 0, "repeat_question": True}

    # STT failure recovery — if transcript is empty (not a deliberate silence),
    # ask the candidate to repeat instead of moving on silently
    if not no_response and not candidate_answer.strip() and session["conversation"]:
        stt_retry_count = session.get("_stt_retry_count", 0)
        if stt_retry_count < 2:
            session["_stt_retry_count"] = stt_retry_count + 1
            log.info(f"[STT-Recovery] Empty transcript, asking to repeat (attempt {stt_retry_count + 1})")
            return {
                "question": "I didn't catch that clearly. Could you please repeat your answer?",
                "should_end": False,
                "pause_prompt": False,
                "llm_ms": 0,
                "repeat_question": True
            }
        else:
            session["_stt_retry_count"] = 0
            log.info("[STT-Recovery] Max retries reached, treating as no response")
            no_response = True

    # Add candidate's answer to history.
    # If the last LLM response was a pause prompt, append to existing answer.
    if session["conversation"]:
        if no_response:
            # Silent turn — record as unanswered so it counts against the candidate,
            # and skip AI-answer detection (there's nothing to analyze).
            session.pop("_last_was_pause", None)
            session["conversation"][-1]["answer"] = ""
        elif session.pop("_last_was_pause", False) and session["conversation"][-1].get("answer"):
            session["conversation"][-1]["answer"] += " " + candidate_answer
        else:
            session["conversation"][-1]["answer"] = candidate_answer
        if not no_response:
            session["conversation"][-1]["reply_kind"] = reply_kind
            session.pop("_stt_retry_count", None)
            if not session.get("first_real_answer_at"):
                session["first_real_answer_at"] = time.time()
            turn_idx = len(session["conversation"]) - 1
            threading.Thread(target=detect_ai_answer, args=(session["conversation"][-1]["answer"], session, turn_idx), daemon=True).start()

    # Check auto-end
    should_end, end_msg = _should_end_interview(session)
    if should_end:
        _end_interview(session, reason=_auto_end_reason(session))
        return {"question": end_msg, "should_end": True}

    # Build prompt with pacing + topic context
    messages, followup_nudge = build_interview_prompt(session)

    phase = _get_interview_phase(session["turn"])
    topics_covered = _get_topics_covered(session)

    pacing = f"\nPHASE: {phase} | Turn: {session['turn']}"
    if topics_covered and not followup_nudge:
        pacing += f"\nTopics covered: {', '.join(topics_covered)}. Ask about DIFFERENT topics."

    llm_answer = (
        "(The candidate did not respond within the time limit. Do not repeat that question — "
        "briefly acknowledge and move on to a NEW question on a different topic.)"
        if no_response else candidate_answer)
    pacing += ("\nKeep it short and conversational: a brief acknowledgement, then ONE clear question. "
                   "A scenario may add one short setup sentence. Never stack multiple questions or a long "
                   "multi-part setup into one turn.")
    if hr_interview.is_hr(session):
        pacing = hr_interview.PACING
    messages.append({"role": "user", "content": llm_answer + pacing})

    if followup_nudge:
        messages.append({"role": "system", "content": followup_nudge})
        log.info(f"[FollowupNudge] INJECTED as final message #{len(messages)}")

    # Single LLM call — handles question generation + behavior detection
    t0_llm = time.time()
    question, usage = call_llm(messages, temperature=0.7, max_tokens=150)
    llm_ms = round((time.time() - t0_llm) * 1000)
    log.info(f"[LLM] {RUNTIME_CONFIG['qgen_model']} {llm_ms}ms — turn {session['turn']} | in={usage['input_tokens']} out={usage['output_tokens']} ${usage['cost_usd']:.4f}")

    # Clean markdown
    question = re.sub(r'\*{1,2}([^*]+)\*{1,2}', r'\1', question)
    question = re.sub(r'`([^`]+)`', r'\1', question)
    question = re.sub(r'#{1,3}\s*', '', question)

    # ── Code-level duplicate guard ───────────────────────────────────────
    # Check if the LLM generated a question too similar to one already asked
    # (this session or recent previous sessions). Retry once if so.
    all_asked = [e["question"] for e in session.get("conversation", [])
                 if e.get("question") and not _is_pause_prompt(e["question"]) and not e.get("is_greeting")]
    all_asked.extend(session.get("_prev_questions_cache", []))
    dup_match = _question_too_similar(question, all_asked)
    if dup_match and "[END_INTERVIEW]" not in question and not followup_nudge:
        log.warning(f"[DupGuard] Duplicate detected — retrying. New: \"{question[:80]}\" matches: \"{dup_match[:80]}\"")
        retry_msg = _dup_retry_instruction(session, dup_match)
        messages.append({"role": "assistant", "content": question})
        messages.append({"role": "user", "content": retry_msg})
        t0_retry = time.time()
        question, usage2 = call_llm(messages, temperature=0.9, max_tokens=150)
        retry_ms = round((time.time() - t0_retry) * 1000)
        llm_ms += retry_ms
        log.info(f"[DupGuard] Retry {retry_ms}ms | in={usage2['input_tokens']} out={usage2['output_tokens']}")
        question = re.sub(r'\*{1,2}([^*]+)\*{1,2}', r'\1', question)
        question = re.sub(r'`([^`]+)`', r'\1', question)
        question = re.sub(r'#{1,3}\s*', '', question)
        usage = {k: usage.get(k, 0) + usage2.get(k, 0) for k in usage}
    _turn_target = _commit_reference(session)

    obs = _obs_entry("LLM_question", RUNTIME_CONFIG["qgen_model"], llm_ms, "success",
                     input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                     cost_usd=usage["cost_usd"],
                     cache_read_tokens=usage.get("cache_read_input_tokens", 0),
                     cache_write_tokens=usage.get("cache_creation_input_tokens", 0))

    # Check behavior tags from LLM
    if hr_interview.is_hr(session):
        question = hr_interview.mark_abuse(question)
    if "[PERSONAL]" in question and ANTICHEAT_FEATURES.get("behavior_guard", {}).get("enabled", True):
        reply = question.replace("[PERSONAL]", "").replace("[FOLLOWUP]", "").strip()
        session["conversation"].append({"question": reply, "answer": None, "turn": session["turn"]})
        session["turn"] += 1
        session.setdefault("obs_log", []).append(obs)
        return {"question": reply, "should_end": False, "llm_ms": llm_ms}

    if "[ABUSIVE]" in question and ANTICHEAT_FEATURES.get("behavior_guard", {}).get("enabled", True):
        reply = question.replace("[ABUSIVE]", "").replace("[FOLLOWUP]", "").strip()
        _end_interview(session, reason="abusive_behavior")
        session["conversation"].append({"question": reply, "answer": None, "turn": session["turn"]})
        session.setdefault("obs_log", []).append(obs)
        if ANTICHEAT_FEATURES.get("abuse_email_alert", {}).get("enabled", True):
            threading.Thread(target=send_abuse_email, args=(session, candidate_answer), daemon=True).start()
        return {"question": reply, "should_end": True, "llm_ms": llm_ms}

    # Check if LLM decided to end the interview
    # The interview runs until the time limit; a stray end tag does not end it.
    llm_end = False
    question = question.replace("[END_INTERVIEW]", "").strip()

    # Tag decisions (follow-up / scenario / type) are NOT made by the main prompt
    # anymore — a background classifier decides them by comparing this question with
    # the previous Q&A. Just strip any stray tag the model might still emit.
    for _t in ("[FOLLOWUP]", "[SCENARIO]", "[CONCEPT]", "[PROJECT]"):
        question = question.replace(_t, "")
    question = question.strip()

    # Pause prompt ("Take your time", "Go ahead") — don't count as a new question.
    is_pause_prompt = _is_pause_prompt(question)
    if is_pause_prompt:
        log.info(f"[Submit] Pause prompt detected — not counting as a turn: \"{question}\"")
        session["_last_was_pause"] = True
    else:
        session.pop("_last_was_pause", None)
        session["conversation"].append(_new_question_entry(session, question, _turn_target, followup_nudge))
        session["turn"] += 1

    # Store LLM timing + cost
    session.setdefault("obs_log", []).append(obs)

    # Fire background jobs for the new question (off the hot path): expected points
    # for scoring, and tag classification (follow-up / scenario / type).
    if not llm_end and not is_pause_prompt:
        resume = session.get("resume", {})
        threading.Thread(target=generate_expected_points,
                         args=(question, resume.get("domain", "physical_design"),
                               resume.get("level", "trained_fresher"), session),
                         daemon=True).start()
        threading.Thread(target=classify_question_tags,
                         args=(session, question), daemon=True).start()

    return {"question": question, "should_end": llm_end, "pause_prompt": is_pause_prompt, "llm_ms": llm_ms}


def _llm_extract_call_name(full_name: str) -> str:
    """Use a cheap LLM to extract the short callable name from a full name."""
    if not full_name.strip():
        return ""
    parts = full_name.strip().split()
    if len(parts) <= 2:
        return parts[0]
    try:
        _ne_t0 = time.time()
        result, _ne_usage = call_llm([{"role": "user", "content":
            f"From this Indian full name, return ONLY the one short first name (given name) "
            f"to call them by in conversation. No surname, no title. Just the name, nothing else.\n"
            f"Name: {full_name}"}],
            model_id="gpt-4o-mini", temperature=0, max_tokens=10)
        _ne_ms = round((time.time() - _ne_t0) * 1000)
        threading.Thread(target=database.log_llm_call, args=(
            "", "LLM_name_extract", "gpt-4o-mini",
            _ne_usage.get("input_tokens", 0), _ne_usage.get("output_tokens", 0),
            _ne_ms, _ne_usage.get("cost_usd", 0.0)), daemon=True).start()
        name = result.strip().strip('"').strip("'").split()[0] if result.strip() else parts[0]
        return name
    except Exception:
        return parts[1] if len(parts) > 2 else parts[0]


def generate_greeting(session) -> str:
    """Let the LLM generate a natural opening based on candidate context."""
    resume = session.get("resume", {})
    email = resume.get("email", "")
    prev_sessions = get_candidate_previous(email, session.get("mode", "mock")) if email else []
    hr = hr_interview.is_hr(session)

    from datetime import datetime, timezone, timedelta
    ist = timezone(timedelta(hours=5, minutes=30))
    hour = datetime.now(ist).hour
    time_of_day = "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"

    # Pick a short callable name from full name using LLM
    full_name = resume.get("candidate_name", "") or ""
    call_name = _llm_extract_call_name(full_name)

    # Get previous greetings to avoid repetition
    prev_greetings = []
    for ps in prev_sessions[-2:]:
        qs = ps.get("questions_asked", [])
        if qs:
            prev_greetings.append(qs[0])

    no_repeat = ""
    if prev_greetings:
        no_repeat = "\n\nDo NOT repeat or rephrase these previous greetings:\n" + "\n".join(f'- "{g}"' for g in prev_greetings) + "\nSay something COMPLETELY different this time."

    hr_rule = "\n- Say in a few words that this is the HR round" if hr else ""
    context = f"""Generate a short opening greeting for {"an HR interview" if hr else "a technical interview"}.

Your name: Sia
Time: {time_of_day}
Candidate name: {call_name}
Returning: {'yes, interviewed ' + str(len(prev_sessions)) + ' time(s) before' if prev_sessions else 'no, first time'}

Rules:
- Maximum 1 sentence, 8-20 words. Never more than 20 words.
- Introduce yourself by name, greet them, ask them to introduce themselves
- First time: "Good evening Veera, I'm Sia. Tell me about yourself."
- Returning: "Good evening Veera, I'm Sia. Thank you for joining again, tell me about yourself."
- Plain spoken. No "thanks so much", "before we dive in", "why don't you" or scripted phrases.
- Do NOT ask technical questions yet
- Do NOT mention domain, scoring, or evaluation
- If returning: acknowledge they're back, don't reveal previous scores
- Sound like a real person, not a script{hr_rule}{no_repeat}"""

    try:
        t0_greet = time.time()
        greeting, greet_usage = call_llm([{"role": "user", "content": context}], temperature=0.8, max_tokens=60)
        greet_ms = round((time.time() - t0_greet) * 1000)
        greeting = re.sub(r'\*{1,2}([^*]+)\*{1,2}', r'\1', greeting).strip()
        session.setdefault("obs_log", []).append(
            _obs_entry("LLM_greeting", RUNTIME_CONFIG["qgen_model"], greet_ms, "success",
                       input_tokens=greet_usage["input_tokens"], output_tokens=greet_usage["output_tokens"],
                       cost_usd=greet_usage["cost_usd"],
                       cache_read_tokens=greet_usage.get("cache_read_input_tokens", 0),
                       cache_write_tokens=greet_usage.get("cache_creation_input_tokens", 0)))
    except:
        name = (resume.get("candidate_name", "") or "").split()[0] if resume.get("candidate_name") else ""
        greeting = f"Good {time_of_day}{' ' + name if name else ''}, I'm Sia. Tell me about yourself."

    if prev_sessions:
        session["is_returning"] = True
        session["previous_sessions"] = len(prev_sessions)

    # Flag the opening turn explicitly. Downstream logic (tag classifier, ledger,
    # type-mix counting) keys off this flag instead of string-matching the greeting
    # wording — the LLM phrases the intro many ways ("telling me about yourself",
    # "walk me through your background", …) and substring guards kept missing them.
    session["conversation"].append({"question": greeting, "answer": None, "turn": 0, "is_greeting": True})
    return greeting


# ── End-of-Interview Evaluation ─────────────────────────────────────────
# Runs ONCE when the interview ends, and ONLY if the candidate actually
# answered enough questions to be judged fairly. Scores the whole transcript
# with a rubric tuned to the candidate's level.

MIN_ANSWERS_FOR_EVAL = int(os.getenv("MIN_ANSWERS_FOR_EVAL", "12"))
EVAL_SWEEP_INTERVAL_SEC = int(os.getenv("EVAL_SWEEP_INTERVAL_SEC", "300"))  # how often the sweeper wakes
EVAL_SWEEP_GRACE_SEC = int(os.getenv("EVAL_SWEEP_GRACE_SEC", "120"))        # don't touch a session updated more recently than this

# Shared output contract. Kept separate from the rubric text so the {...} braces
# here never collide with prompt placeholders (we fill with str.replace, not
# str.format, precisely so these JSON braces survive untouched).
_EVAL_JSON_SCHEMA = """{
  "overall_score": <integer 0-10>,
  "recommendation": "strong_yes|yes|maybe|no|strong_no",
  "level_fit": "below_level|at_level|above_level",
  "verdict": "one-line hire verdict",
  "per_question": [{"q": <main question number>, "followup_qs": [<list of followup Q numbers grouped with this main question, empty if none>], "question": "<first ~10 words of main question>", "score": <0-10>, "comment": "one short clause", "covered": ["point user covered", "..."], "missed": ["point user missed", "..."]}],
  "communication_score": <integer 0-10>,
  "communication": "1-2 sentences on clarity, structure, and how they explain reasoning",
  "strengths": ["short bullet", "..."],
  "weaknesses": ["short bullet", "..."],
  "topic_breakdown": [{"topic": "", "score": <0-10>, "comment": ""}],
  "red_flags": ["only genuine concerns; [] if none"],
  "summary": "3-4 sentence overall assessment"
}"""

# Appended to every level rubric: the numbered transcript, the per-question and
# communication scoring instructions, and the JSON contract.
_EVAL_TASK = """FULL TRANSCRIPT (each question is numbered [Q1], [Q2], ...; [A1] is the answer to [Q1]):
Follow-up questions are explicitly marked with [FOLLOWUP_OF Qn] — for example, "[Q4] [FOLLOWUP_OF Q3] You mentioned skew but what about insertion delay?" means Q4 is a follow-up to Q3.

{transcript}

QUESTION GROUPING — CRITICAL:
The transcript ends with a QUESTION GROUPS section listing exactly which questions to group. Follow it exactly.
Questions marked [FOLLOWUP_OF Qn] are follow-ups — they MUST be merged with their parent into ONE per_question entry. The "per_question" array must have exactly ONE entry per group listed in QUESTION GROUPS. NEVER create a separate entry for a follow-up question — if Q5 is a follow-up of Q3, there must be NO entry with "q": 5, only an entry with "q": 3 and "followup_qs": [5].
The score for each group reflects the candidate's COMBINED performance across the main question AND all its follow-ups. If the candidate missed a point initially but covered it in a follow-up, give credit.

In addition to the overall assessment, do ALL of these:
- Score each group from QUESTION GROUPS as ONE entry in "per_question". Judge the candidate's combined technical merit across all answers in the group at THIS candidate's level.

SPEECH-TO-TEXT MISHEARINGS — the answers were spoken and transcribed automatically, so some words are misheard. Read each misheard word as the term the candidate clearly meant ONLY when it sounds like / is spelled close to a real term AND fits the question, e.g. "grip command" → grep, "RedZad adapter" → reg adapter, "electrovibration" → electromigration, "tick-tock timescale" → `timescale, "UML" → UVM, "grid coding" → Gray coding. Then score the answer with that term.
- Correct only those single words or short phrases. Do NOT rewrite, complete or improve the answer, and do NOT credit any point, step or reasoning the candidate did not actually say.
- If you cannot tell which term was meant, leave it as it is.
- Never reduce a score for spelling or for a misheard word; judge only the technical content. A correct answer with misheard terms must get the SAME score as the same answer spelled correctly — do not deduct for "garbled", "unclear" or "imprecise" terminology caused by transcription, and do not mention it in the comment.

SCORING PHILOSOPHY — read carefully, this is STRICT:
- Score each answer based purely on the DEPTH, SPECIFICITY, and CORRECTNESS the candidate demonstrates in their response. High scores require genuine understanding shown through concrete examples, specific numbers, real decisions, actual tool usage, or causal reasoning. Textbook definitions without application score LOW.

SPECIAL CASE — INTRODUCTION QUESTION ("tell me about yourself", "introduce yourself"):
The introduction question uses DIFFERENT criteria than technical questions. It tests LISTENING, COMMUNICATION, and COMPLETENESS:

INTRODUCTION SCORING SCALE (0-10):
- 8-10: Complete introduction (name, education with branch/year, experience/internships/projects, skills/interests). Well-structured, professional.
- 6-7: Covers most elements (name, education, some experience or skills). May be slightly incomplete but shows effort.
- 4-5: Basic introduction (name + education only). Missing experience/skills.
- 2-3: Very incomplete (only name or only education). Missing most expected elements.
- 0-1: Barely answered or completely off-topic.

CRITICAL for introductions:
- Expected elements: name, education (branch + year), experience/internships/projects, skills/interests.
- Do NOT reduce the score for how the candidate says or spells the interviewer's name, or for not using it at all. The transcript comes from speech-to-text and often garbles names ("Sia" may appear as "Siya", "See ya", etc.).
- Do NOT reduce the score if the candidate does not mention their current employment status, current role, or what they have been doing since graduation.

TECHNICAL QUESTIONS - PER-QUESTION SCORING SCALE (enforce these thresholds):
- 9-10: Deep understanding with specifics (numbers, decisions, debugging steps, tool commands, causal reasoning). Goes beyond textbook.
- 7-8: Solid correct answer with reasoning. Explains WHY, not just WHAT. May be textbook-based but shows clear comprehension.
- 5-6: Correct concept but basic/verbose explanation. Textbook level with some reasoning. Acceptable for trained freshers.
- 3-4: Partially correct OR very surface-level. Major gaps but shows SOME understanding of the topic.
- 1-2: WRONG answer, confused explanation, contradictory statements, or major conceptual errors.
- 0: No answer, completely off-topic, or nonsensical response.

CRITICAL — Apply these rules strictly (score MUST match the description, not default to 5):
- NONSENSICAL, gibberish, or non-English noise → score 0, NEVER above 1
- OFF-TOPIC, blank, or "I don't know" answers → score 0-1, NEVER above 2
- WRONG/REVERSED concepts (e.g., "immediate assertions take delay, concurrent don't" when it's the opposite) → score 1-2, NEVER above 3
- CONFUSED/CONTRADICTORY explanations → score 1-2, NEVER above 3
- INCORRECT answer (factually wrong, even if confident) → score 1-2, NEVER 5+
- SUPERFICIAL without wrong information (names concept but no depth) → score 3-4
- CORRECT but basic/textbook → score 5-6
- A score of 5+ means the answer is FACTUALLY CORRECT. If the core answer is wrong, nonsensical, or missing, the score MUST be below 5.

- HONESTY / NOT-APPLICABLE (apply strictly): If the candidate truthfully says they did NOT encounter or use something (e.g. "I didn't face metastability", "we didn't use that technique"), do NOT penalize them for it. A truthful "I didn't work on that" is honest self-awareness and should NOT lower the score. Score ONLY on what they claim to have done or know. You MAY still expect them to explain techniques THEY brought up (e.g., if they say "I used gray-code pointers", it's fair to want why).
- EARNED CREDIT: Score what the candidate DID demonstrate well, not what they omitted. A strong answer with depth on the key aspects of a question scores well even if it doesn't cover every possible angle. A weak answer covers vocabulary without lived detail.
- DEPTH GATES CREDIT: Naming a concept is not the same as explaining it. "We used clock-domain crossing" with no further detail earns almost nothing. "We used a 2FF synchronizer because the input was async, and I verified it in CDC analysis using Spyglass" shows real work and earns credit. Reserve high scores (7-10) for answers with genuine specifics.
- Score the candidate's COMMUNICATION skills 0-10 in "communication_score": clarity, structure, conciseness, and how well they explain their reasoning. Judge HOW they communicate, independent of technical correctness.

PER-QUESTION COVERAGE TRACKING (does NOT affect the score, purely informational):
For each question in "per_question", populate two arrays:
- "covered": List the key points/concepts the candidate successfully explained or demonstrated understanding of in their answer
- "missed": List the key points/concepts that would be expected for a complete answer but the candidate did not mention or address
These arrays help the user understand what was covered vs what was missed, independent of the score. Keep each point concise (3-8 words).

Return ONLY valid JSON, no prose, no markdown fences:
""" + _EVAL_JSON_SCHEMA

_EVAL_PROMPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eval_prompts")

def _load_eval_prompt(level: str) -> str:
    """Load level-specific rubric from eval_prompts/{level}.md and append the
    shared task + JSON schema. Keeping _EVAL_TASK inline (not in the file)
    means the JSON contract has a single source of truth."""
    path = os.path.join(_EVAL_PROMPTS_DIR, f"{level}.md")
    with open(path, "r", encoding="utf-8") as f:
        rubric = f.read().rstrip() + "\n\n"
    return rubric + _EVAL_TASK

EVAL_PROMPTS = {
    "trained_fresher": _load_eval_prompt("trained_fresher"),
    "experienced_junior": _load_eval_prompt("experienced_junior"),
    "experienced_senior": _load_eval_prompt("experienced_senior"),
}
# Pristine copies for the admin "Reset to Default" action.
_DEFAULT_EVAL_PROMPTS = dict(EVAL_PROMPTS)


def get_eval_prompt(level: str) -> str:
    """Pick the eval prompt for a level. fresh_graduate maps to trained_fresher
    (both are course-completion level), experienced levels use their own rubrics."""
    if level == "fresh_graduate":
        level = "trained_fresher"  # Same rubric - both are course-completion students
    return EVAL_PROMPTS.get(level, EVAL_PROMPTS["trained_fresher"])


def _fill_eval_prompt(template: str, **kw) -> str:
    """Substitute {key} placeholders without str.format — the JSON schema in the
    template contains literal braces that str.format would choke on."""
    out = template
    for k, v in kw.items():
        out = out.replace("{" + k + "}", str(v))
    return out


from difflib import SequenceMatcher
STT_FIX_MIN_SIMILARITY = 0.6   # spelling similarity a fix needs (difflib ratio); "tree"/"grep" is 0.50
_STT_FIX_SYSTEM = (
    "The answers below were spoken by a VLSI interview candidate and transcribed by speech-to-text, "
    "so some technical words are misheard (\"grip\" for grep, \"electrovibration\" for electromigration, "
    "\"RedZad adapter\" for reg adapter, \"set up slack\" for setup slack, \"UML\" for UVM). For each answer, "
    "list ONLY the misheard words or short phrases and the technical term the candidate clearly meant, "
    "judging by the sound/spelling AND the question. Rules:\n"
    "- \"from\" must be copied exactly from the answer; \"to\" is the intended term, at most 4 words.\n"
    "- \"to\" must SOUND like \"from\" (a mishearing), not just be the right answer. If the candidate "
    "said a different real term (e.g. \"tree\" when the answer is grep), keep it — that is their answer.\n"
    "- Never fix grammar, add missing content, complete an idea or change what the candidate claimed.\n"
    "- Skip anything you are not sure about. Most answers need no fix.\n"
    "Return ONLY JSON: {\"fixes\": [{\"q\": <answer number>, \"from\": \"...\", \"to\": \"...\"}]}")


def _stt_corrected_conversation(session) -> tuple:
    """Scoring only: a copy of the conversation with misheard technical words replaced (one LLM
    call, RUNTIME_CONFIG stt_fix_model, default gpt-4.1-mini). The stored transcript is never
    changed. Returns (conversation, applied fixes). On any error the original conversation."""
    conv = [dict(e) for e in session.get("conversation", [])]
    items = [(i, e) for i, e in enumerate(conv) if (e.get("question") or "").strip() and (e.get("answer") or "").strip()]
    if not items:
        return conv, []
    text = "\n".join(f"[{n}] Q: {e['question'].strip()}\n[{n}] A: {e['answer'].strip()}" for n, (_, e) in enumerate(items, 1))
    try:
        model = RUNTIME_CONFIG.get("stt_fix_model") or "gpt-4.1-mini"
        t0 = time.time()
        raw, usage = call_llm([{"role": "system", "content": _STT_FIX_SYSTEM}, {"role": "user", "content": text[:30000]}],
                              model_id=model, temperature=0.0, max_tokens=1500)
        session.setdefault("obs_log", []).append(
            _obs_entry("LLM_stt_fix", model, round((time.time() - t0) * 1000),
                       input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
                       cost_usd=usage.get("cost_usd", 0.0), cache_read_tokens=usage.get("cache_read_input_tokens", 0)))
        fixes = (safe_json(raw) or {}).get("fixes") or []
    except Exception as e:
        log.warning(f"[STTFix] {str(session.get('id', ''))[:8]} skipped: {e}")
        return conv, []
    applied = []
    for f in fixes if isinstance(fixes, list) else []:
        try:
            n, src, dst = int(f.get("q")), str(f.get("from", "")).strip(), str(f.get("to", "")).strip()
        except (TypeError, ValueError, AttributeError):
            continue
        if not (1 <= n <= len(items)) or not src or not dst or src.lower() == dst.lower() \
                or len(dst.split()) > 4 or len(src.split()) > 6:
            continue
        # must be spelled close to what was said ("grip"/"grep" 0.75), not a different answer
        # ("tree"/"grep" 0.50, "validator"/"full adder" 0.32)
        if SequenceMatcher(None, src.lower(), dst.lower()).ratio() < STT_FIX_MIN_SIMILARITY:
            continue
        e = items[n - 1][1]
        pat = re.compile(r"(?<!\w)" + re.escape(src) + r"(?!\w)", re.I)
        if not pat.search(e["answer"]):
            continue   # must be words that are really in the answer
        e["answer"] = pat.sub(dst, e["answer"])
        applied.append({"q": n, "from": src, "to": dst})
    if applied:
        log.info(f"[STTFix] {str(session.get('id', ''))[:8]} {len(applied)} fixes: "
                 + "; ".join(f"{a['from']} -> {a['to']}" for a in applied[:12]))
    return conv, applied


def _build_eval_transcript(session, max_chars: int = 25000) -> str:
    """Render the conversation as numbered Q/A pairs so the evaluator can map a
    per-question score back to each question by its number.
    Includes pre-generated expected points so the evaluator doesn't regenerate them.
    Marks follow-up questions with [FOLLOWUP_OF Q{parent}] and appends a
    QUESTION GROUPS summary so the evaluator knows exactly which to combine."""
    lines = []
    n = 0
    last_main_q = 0
    groups = {}  # main_q_num -> [followup_q_nums]
    for e in session.get("conversation", []):
        q = (e.get("question") or "").strip()
        if not q:
            continue
        n += 1
        a = (e.get("answer") or "").strip()
        if e.get("unscored"):
            lines.append(f"[Q{n}] [NOT SCORED] {q}")
        elif e.get("is_followup") and last_main_q > 0:
            lines.append(f"[Q{n}] [FOLLOWUP_OF Q{last_main_q}] {q}")
            groups.setdefault(last_main_q, []).append(n)
        else:
            lines.append(f"[Q{n}] {q}")
            last_main_q = n
            groups.setdefault(n, [])
        # Expected points removed per user request - evaluate purely on answer quality
        lines.append(f"[A{n}] {a if a else '(no answer)'}")

    if groups:
        lines.append("")
        lines.append("QUESTION GROUPS (produce exactly ONE per_question entry per group):")
        for main_q in sorted(groups):
            fups = groups[main_q]
            if fups:
                lines.append(f"  - Q{main_q} + follow-ups Q{', Q'.join(str(f) for f in fups)} → one entry with q={main_q}, followup_qs={fups}")
            else:
                lines.append(f"  - Q{main_q} → one entry with q={main_q}, followup_qs=[]")

    return "\n".join(lines)[:max_chars]


def _enforce_followup_grouping(session, per_question: list) -> list:
    """Post-process per_question to enforce correct follow-up grouping.
    Uses the is_followup flag stored on conversation entries as ground truth.
    Merges any standalone follow-up entries into their parent, and removes duplicates."""
    if not per_question:
        return per_question

    # Build ground-truth groups from conversation entries
    groups = {}  # main_q_num -> [followup_q_nums]
    followup_set = set()  # all q nums that are follow-ups
    n = 0
    last_main = 0
    for e in session.get("conversation", []):
        if not (e.get("question") or "").strip():
            continue
        n += 1
        if e.get("is_followup") and last_main > 0:
            groups.setdefault(last_main, []).append(n)
            followup_set.add(n)
        else:
            groups.setdefault(n, [])
            last_main = n

    if not followup_set:
        return per_question

    # Index LLM entries by q number
    by_q = {}
    for item in per_question:
        q = item.get("q")
        if isinstance(q, (int, float)):
            by_q[int(q)] = item

    # Build merged result: one entry per main question
    merged = []
    seen_main = set()
    for item in per_question:
        q = int(item.get("q", 0))
        if q in followup_set:
            continue  # skip standalone follow-up entries
        if q in seen_main:
            continue
        seen_main.add(q)

        expected_fups = groups.get(q, [])
        existing_fups = [int(f) for f in (item.get("followup_qs") or []) if isinstance(f, (int, float, str))]
        try:
            existing_fups = [int(f) for f in existing_fups]
        except (TypeError, ValueError):
            existing_fups = []

        # Merge follow-up data from standalone entries the LLM created
        all_fups = sorted(set(expected_fups) | set(existing_fups))
        for fq in expected_fups:
            fq_item = by_q.get(fq)
            if fq_item:
                # LLM generates "missed", not "missing_points" - support both for backward compat
                for pt in (fq_item.get("missed") or fq_item.get("missing_points") or []):
                    if pt not in (item.get("missed") or []):
                        item.setdefault("missed", []).append(pt)
                # Also merge covered points from follow-ups
                for pt in (fq_item.get("covered") or []):
                    if pt not in (item.get("covered") or []):
                        item.setdefault("covered", []).append(pt)

        item["followup_qs"] = all_fups
        merged.append(item)

    if merged:
        before = len(per_question)
        after = len(merged)
        if before != after:
            log.info(f"[Eval] Enforced grouping: {before} entries → {after} groups (merged {before - after} follow-ups)")
        return merged
    return per_question


def _drop_unscored(session, per_question: list) -> list:
    """Remove entries for questions that must not count (HR: location, salary, closing)."""
    asked = [e for e in session.get("conversation", []) if (e.get("question") or "").strip()]
    skip = {n for n, e in enumerate(asked, 1) if e.get("unscored")}
    return [p for p in per_question or [] if p.get("q") not in skip] if skip else per_question


_eval_locks = {}  # per-session locks to prevent duplicate evaluation

def _score_percentage(result: dict) -> int:
    """Overall percentage = average of the per-question scores (0-10, follow-ups already merged
    into their main question) × 10, rounded DOWN — e.g. 4.375 → 43%. The model's overall_score is
    a whole number (4.375 came back as 5 → 50%, which passed a 50% mark). Falls back to
    overall_score × 10 when there are no per-question scores."""
    scores = []
    for p in result.get("per_question") or []:
        try:
            scores.append(float(p.get("score")))
        except (TypeError, ValueError):
            continue
    if scores:
        # round(…, 6) first so float noise (5.6*10 = 55.999…) doesn't drop a whole point
        return int(round(sum(scores) / len(scores) * 10, 6))
    return int(round(float(result.get("overall_score")) * 10, 6))


def _sanity_check_eval(parsed: dict, sid: str):
    """Post-evaluation sanity check — fix obvious score inconsistencies."""
    pq = parsed.get("per_question", [])
    if not pq:
        return
    scores = [q.get("score", 0) for q in pq if isinstance(q.get("score"), (int, float))]
    if not scores:
        return
    avg_pq = sum(scores) / len(scores)
    overall = parsed.get("overall_score")
    if not isinstance(overall, (int, float)):
        return
    # If overall score deviates more than 3 points from per-question average, correct it
    if abs(overall - avg_pq) > 3:
        corrected = round(avg_pq)
        log.warning(f"[Eval] {sid[:8]} Sanity fix: overall_score {overall} → {corrected} "
                    f"(per-question avg {avg_pq:.1f}, gap={abs(overall - avg_pq):.1f})")
        parsed["overall_score"] = corrected
        parsed["_sanity_corrected"] = True
    # Recommendation must match score range (use potentially corrected score)
    final_score = parsed.get("overall_score")
    rec = parsed.get("recommendation", "")
    if final_score >= 8 and rec in ("no", "strong_no"):
        parsed["recommendation"] = "yes"
        log.warning(f"[Eval] {sid[:8]} Sanity fix: rec '{rec}' → 'yes' (score={final_score})")
    elif final_score <= 3 and rec in ("yes", "strong_yes"):
        parsed["recommendation"] = "no"
        log.warning(f"[Eval] {sid[:8]} Sanity fix: rec '{rec}' → 'no' (score={overall})")


def evaluate_interview(session) -> dict:
    """Score the full interview once it ends. Gated on MIN_ANSWERS_FOR_EVAL.
    Idempotent (skips if already evaluated) and safe to run in a background
    thread — it persists via targeted jsonb_set, never a full session writeback."""
    sid = session.get("id", "")

    # Per-session lock to prevent race between async eval and sweeper
    if sid not in _eval_locks:
        _eval_locks[sid] = threading.Lock()
    if not _eval_locks[sid].acquire(blocking=False):
        existing = session.get("evaluation")
        return existing or {"status": "skipped", "reason": "evaluation already in progress"}

    try:
        # Don't evaluate twice (e.g. should_end fires, then the client calls /end-session).
        existing = session.get("evaluation")
        if existing and existing.get("status") in ("done", "skipped"):
            return existing

        answered = _count_answered(session)
        hr, min_answers = hr_interview.is_hr(session), _min_answers(session)
        if answered < min_answers:
            result = {"status": "skipped", "answered": answered,
                      "min_questions": min_answers,
                      "reason": f"only {answered} answered (need {min_answers})",
                      "summary": (f"Not scored: {answered} of the required {min_answers} "
                                  f"main questions were answered. This result is final.")}
            session["evaluation"] = result
            if database.is_available():
                database.save_session_evaluation(sid, result)
                redis_cache.delete_session(sid)
            log.info(f"[Eval] Skipped {sid[:8]} — {answered}/{min_answers} answered")
            return result

        resume = session.get("resume", {})
        level = resume.get("level", "trained_fresher")
        prompt = _fill_eval_prompt(
            hr_interview.eval_prompt(_EVAL_JSON_SCHEMA) if hr else get_eval_prompt(level),
            name=resume.get("candidate_name", "Candidate"),
            domain=str(resume.get("domain", "VLSI")).replace("_", " "),
            level=level.replace("_", " "),
            years=resume.get("years_experience", 0),
            num_answers=answered,
            transcript="{transcript}",
        )
        # Score from a copy with misheard technical words fixed; the stored transcript is unchanged.
        # (technical terms don't affect an HR score, so HR skips that call)
        fixed_conv, stt_fixes = (session.get("conversation", []), []) if hr else _stt_corrected_conversation(session)
        transcript = _build_eval_transcript({**session, "conversation": fixed_conv})
        prompt = prompt.replace("{transcript}", transcript, 1)

        model = RUNTIME_CONFIG.get("eval_model", "gpt-4o-mini")
        log.info(f"[Eval] {sid[:8]} — transcript length: {len(transcript)} chars, answered: {answered}, level: {level}, model: {model}")
        t0 = time.time()
        try:
            raw, usage = call_llm([{"role": "user", "content": prompt}],
                                  model_id=model, temperature=0.2, max_tokens=20000)
        except Exception as e:
            log.error(f"[Eval] LLM call failed for {sid[:8]}: {e}")
            result = {"status": "error", "answered": answered, "error": str(e)}
            session["evaluation"] = result
            if database.is_available():
                database.save_session_evaluation(sid, result)
                redis_cache.delete_session(sid)
            return result
        eval_ms = round((time.time() - t0) * 1000)

        log.info(f"[Eval] {sid[:8]} — raw response length: {len(raw)} chars, first 300: {raw[:300]}")
        parsed = safe_json(raw) or {}
        if parsed:
            parsed["per_question"] = _enforce_followup_grouping(session, parsed.get("per_question", []))
            parsed["per_question"] = _drop_unscored(session, parsed["per_question"])
            _sanity_check_eval(parsed, sid)
        result = {
            "status": "done",
            "answered": answered,
            "level": level,
            "model": model,
            "latency_ms": eval_ms,
            "cost_usd": round(usage["cost_usd"], 6),
            "ts": time.time(),
            **parsed,
            "stt_fixes": stt_fixes,   # misheard words read as the intended term for scoring
        }
        if not parsed:
            result["parse_error"] = True
            result["raw_response"] = raw[:2000]
            log.error(f"[Eval] {sid[:8]} — PARSE FAILED! Raw response:\n{raw[:1000]}")
        else:
            # Pass mark in effect at scoring time is stored with the result, so a
            # later admin change doesn't silently flip past results.
            try:
                score_pct = _score_percentage(result)
                # overall_score follows the same average (the LMS shows overall_score × 10),
                # so the shown score, pass/fail and placement all come from one number.
                # The model's own whole-number judgement is kept for reference.
                result["model_overall_score"] = result.get("overall_score")
                result["overall_score"] = score_pct / 10
                pass_pct = _setting("hr_pass_percentage" if hr else "pass_percentage")
                result.update(score_percentage=score_pct, pass_percentage=pass_pct,
                              passed=score_pct >= pass_pct)
                # A fail can never be a hire recommendation (the model judges it on its own,
                # ignoring the pass mark); its original pick is kept for reference.
                if not result["passed"] and result.get("recommendation") in ("yes", "strong_yes"):
                    result["model_recommendation"] = result["recommendation"]
                    result["recommendation"] = "no"
                    log.info(f"[Eval] {sid[:8]} recommendation {result['model_recommendation']} -> no "
                             f"(failed: {score_pct}% < {pass_pct}%)")
            except (TypeError, ValueError):
                pass

        session["evaluation"] = result

        obs = _obs_entry("LLM_evaluation", model, eval_ms, "success" if parsed else "failure",
                         input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                         cost_usd=usage["cost_usd"],
                         cache_read_tokens=usage.get("cache_read_input_tokens", 0),
                         cache_write_tokens=usage.get("cache_creation_input_tokens", 0))
        session.setdefault("obs_log", []).append(obs)

        if database.is_available():
            database.save_session_evaluation(sid, result)
            database.append_session_obs(sid, obs)
            redis_cache.delete_session(sid)  # these jsonb_set writes bypassed the cache

        log.info(f"[Eval] {sid[:8]} ({level}): score={result.get('overall_score', '?')} "
                 f"rec={result.get('recommendation', '?')} {eval_ms}ms ${usage['cost_usd']:.4f}")

        # LMS fetches results directly from the DB (lms_interview_results view).
        # Push callback kept for backward compat with any older LMS integration.
        if session.get("lms_callback_url"):
            threading.Thread(target=_lms_callback, args=(session,), daemon=True).start()

        return result
    finally:
        _eval_locks.pop(sid, None)


def _finish_stale_session(session, run_eval):
    # Eval first so the history row and comparison see the final score. Saving
    # history also makes a closed-tab interview count toward the student's limit.
    if run_eval:
        evaluate_interview(session)
    if _count_answered(session) >= 1:
        save_candidate_session(session)


def _evaluate_async(session):
    """Run evaluation off the request path so the candidate's closing message
    isn't delayed. Call only AFTER the final full-session writeback, so the
    thread's targeted jsonb_set lands on top of it rather than being overwritten."""
    threading.Thread(target=evaluate_interview, args=(session,), daemon=True).start()


def _eval_sweeper_loop():
    """Catch sessions whose foreground eval never ran (browser closed, worker
    restart, missing [END_INTERVIEW]). Picks up any ended session without an
    evaluation that's been idle past the grace window."""
    while True:
        try:
            time.sleep(EVAL_SWEEP_INTERVAL_SEC)
            if not database.is_available():
                continue
            pending = database.list_ended_sessions_needing_eval(EVAL_SWEEP_GRACE_SEC)
            if pending:
                log.info(f"[EvalSweep] {len(pending)} ended session(s) need evaluation")
            for sess in pending:
                try:
                    evaluate_interview(sess)
                except Exception as e:
                    log.error(f"[EvalSweep] {sess.get('id', '?')[:8]} failed: {e}")
        except Exception as e:
            log.error(f"[EvalSweep] loop error: {e}")


threading.Thread(target=_eval_sweeper_loop, daemon=True, name="eval-sweeper").start()


STALE_SESSION_SEC = int(os.getenv("STALE_SESSION_SEC", "3600"))  # 1 hour

def _stale_session_sweeper():
    """End sessions that have been running for over 1 hour (based on started_at).
    Catches candidates who disconnected mid-interview, browser closed, etc.
    Runs every 5 minutes alongside the eval sweeper."""
    while True:
        try:
            time.sleep(300)  # check every 5 minutes
            if not database.is_available():
                continue
            import json as _json
            current_time = time.time()
            with database.get_conn() as conn:
                with conn.cursor() as cur:
                    # Find active/interview/greeting sessions where started_at is older than STALE_SESSION_SEC
                    cur.execute("""
                        SELECT session_id, session_data FROM active_sessions
                        WHERE session_data->>'phase' NOT IN ('ended')
                        LIMIT 100
                    """)
                    all_active = cur.fetchall()

            # Filter by started_at from session data (not updated_at from DB)
            stale = []
            for sid, data in all_active:
                try:
                    if isinstance(data, str):
                        data = _json.loads(data)
                    started_at = data.get("started_at", 0)
                    if started_at and (current_time - started_at) > STALE_SESSION_SEC:
                        stale.append((sid, data))
                except Exception as e:
                    log.error(f"[StaleSweep] Error parsing session {sid[:8]}: {e}")

            if not stale:
                continue
            log.info(f"[StaleSweep] Found {len(stale)} stale session(s) to end")
            for sid, data in stale:
                try:
                    # data is already parsed in the filter loop above
                    turns = data.get("turn", 0)
                    name = data.get("resume", {}).get("candidate_name", "?")
                    _end_interview(data, reason="stale_timeout")
                    database.save_active_session(sid, data)
                    log.info(f"[StaleSweep] Ended {sid[:8]} ({name}, turn {turns}, "
                             f"runtime {data['duration_minutes']}min)")
                    run_eval = turns >= _min_answers(data)
                    if run_eval or _count_answered(data) >= 1:
                        threading.Thread(target=_finish_stale_session, args=(data, run_eval),
                                         daemon=True).start()
                except Exception as e:
                    log.error(f"[StaleSweep] Failed to end {sid[:8]}: {e}")
        except Exception as e:
            log.error(f"[StaleSweep] loop error: {e}")


threading.Thread(target=_stale_session_sweeper, daemon=True, name="stale-sweeper").start()

# cognition agent disabled
# import cognition
# cognition.start_sweeper()


# ── API Endpoints ────────────────────────────────────────────────────────

@app.get("/")
async def index():
    from starlette.responses import RedirectResponse
    return RedirectResponse(LMS_REDIRECT_URL)

@app.get("/interview")
async def interview_page(session_id: str = None):
    if not session_id:
        from starlette.responses import RedirectResponse
        return RedirectResponse(LMS_REDIRECT_URL)
    resp = HTMLResponse(open("templates/voice_agent_ui.html", encoding="utf-8").read())
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.get("/interview/v2", response_class=HTMLResponse)
async def interview_v2_page():
    return HTMLResponse(open("templates/interview_v2.html", encoding="utf-8").read())


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return open("templates/admin.html", encoding="utf-8").read()

@app.get("/review/{token}", response_class=HTMLResponse)
async def shared_review_page(token: str):
    """Serve read-only review page for a shared session link."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        if payload.get("type") != "share":
            raise HTTPException(403, "Invalid share link")
    except JWTError:
        raise HTTPException(403, "Share link expired or invalid")
    return open("templates/shared_review.html", encoding="utf-8").read()


# ── Speaker Verification (Resemblyzer only) ─────────────────────────────
_resemblyzer_encoder = None

def _get_resemblyzer_encoder():
    global _resemblyzer_encoder
    if _resemblyzer_encoder is None:
        from resemblyzer import VoiceEncoder
        _resemblyzer_encoder = VoiceEncoder()
        log.info("[Speaker] Resemblyzer encoder loaded")
    return _resemblyzer_encoder

def _to_wav16k(audio_bytes):
    """Convert webm/any audio → 16kHz mono via ffmpeg. Returns (numpy_array, torch_tensor)."""
    import torch, soundfile as sf, subprocess
    in_path = tempfile.mktemp(suffix=".webm")
    out_path = tempfile.mktemp(suffix=".wav")
    try:
        with open(in_path, "wb") as f:
            f.write(audio_bytes)
        subprocess.run(
            ["ffmpeg", "-y", "-i", in_path, "-ar", "16000", "-ac", "1", "-f", "wav", out_path],
            capture_output=True, timeout=10,
        )
        data, sr = sf.read(out_path, dtype="float32")
        return data, torch.from_numpy(data).unsqueeze(0)
    finally:
        for p in (in_path, out_path):
            try: os.remove(p)
            except: pass

# ── Background Speaker Verification (anti-cheat) ─────────────────────────

import random as _random

SPEAKER_VERIFY_THRESHOLD = 0.78  # Resemblyzer cosine similarity threshold (genuine speakers seen at 0.80-0.92)
SPEAKER_MIN_AUDIO_SEC = 15.0    # Minimum audio length for reliable embedding
SPEAKER_MAX_AUDIO_SEC = 30.0    # Cap how much audio gets embedded per turn


def _patch_session(session_id, updates=None, pops=()):
    """Apply a few keys to the LATEST stored session instead of writing a snapshot back.

    The speaker check runs in a thread holding the session as it looked at
    /api/transcribe time. DatabaseSessions deserializes a fresh dict on every read, so
    that thread owns a *copy* — writing the whole thing back races with the same turn's
    /api/stream-answer write, and whichever lands second silently wipes the other's
    changes (the reference embedding, or the turn's question/answer). Re-read, patch,
    write. This is the only way a background thread can durably change one field."""
    latest = sessions.get(session_id)
    if latest is None:
        return None
    if updates:
        latest.update(updates)
    for k in pops:
        latest.pop(k, None)
    sessions[session_id] = latest
    return latest


SPEAKER_MISMATCH_TOLERANCE = 2  # end interview after this many consecutive mismatched ANSWERS

# Voice reference + mismatch count per session, kept in process memory. The session
# copy is not reliable for these: /api/stream-answer writes back the session it read
# before the background check finished, wiping speaker_ref_embedding and the count.
# The session fields are still written (admin/LMS read them) and used after a restart.
_speaker_state: dict = {}
_speaker_lock = threading.Lock()


def _speaker_ref(session):
    ref = _speaker_state.get(session.get("id"), {}).get("ref")
    return ref if ref is not None else session.get("speaker_ref_embedding")


def _set_speaker_ref(session_id, emb_list, pops=()):
    with _speaker_lock:
        _speaker_state.setdefault(session_id, {})["ref"] = emb_list
    _patch_session(session_id, {"speaker_ref_embedding": emb_list}, pops=pops)


def _speaker_verified(session_id, session):
    """A verified turn clears the consecutive-mismatch count."""
    with _speaker_lock:
        st = _speaker_state.setdefault(session_id, {})
        had = st.get("count", session.get("speaker_mismatch_count", 0))
        st["count"] = 0
    if had:
        _patch_session(session_id, updates={"speaker_mismatch_count": 0, "speaker_mismatch_warning": False})
    return had


def _terminate_for_speaker_mismatch(session_id, entry):
    """Record a mismatch. Warn on the first mismatched answer, end on the 2nd consecutive one.
    A long answer is sent in several chunks; all chunks of one answer count once."""
    latest = sessions.get(session_id)
    if latest is None:
        return 0
    turn = entry.get("turn")
    with _speaker_lock:
        st = _speaker_state.setdefault(session_id, {})
        st.setdefault("count", latest.get("speaker_mismatch_count", 0))
        same_answer = st["count"] > 0 and st.get("mismatch_turn") == turn
        if not same_answer:
            st["count"] += 1
            st["mismatch_turn"] = turn
        count = st["count"]
    latest["speaker_mismatch_count"] = count
    latest.setdefault("speaker_mismatches", []).append(entry)
    if same_answer:
        sessions[session_id] = latest
        log.warning(f"[Resemblyzer] {session_id[:8]} — mismatch again in the same answer (turn {turn}, "
                    f"score={entry.get('score')}) - already counted, not escalating")
        return count

    if count >= SPEAKER_MISMATCH_TOLERANCE:
        latest["speaker_mismatch"] = True
        if latest.get("phase") != "ended":
            _end_interview(latest, reason="speaker_verification_failed")
        sessions[session_id] = latest
        log.warning(f"[Resemblyzer] {session_id[:8]} — MISMATCH #{count} at turn {entry.get('turn')} "
                    f"(score={entry.get('score')}) - INTERVIEW TERMINATED")
    else:
        latest["speaker_mismatch_warning"] = True
        sessions[session_id] = latest
        log.warning(f"[Resemblyzer] {session_id[:8]} — MISMATCH #{count} at turn {entry.get('turn')} "
                    f"(score={entry.get('score')}) - WARNING (will end on next mismatch)")
    return count


def _flag_ai_answer(session_id, entry):
    """Record an AI-generated-answer detection for admin review. Does NOT end
    the interview (unlike speaker mismatch) -- flagged only, so a false
    positive doesn't cut off a legitimate candidate."""
    latest = sessions.get(session_id)
    if latest is None:
        return 0
    count = latest.get("ai_answer_count", 0) + 1
    latest["ai_answer_count"] = count
    latest.setdefault("ai_answer_detections", []).append(entry)
    latest["ai_answer_detected"] = True
    sessions[session_id] = latest
    log.warning(f"[AI Detect] {session_id[:8]} — AI-GENERATED ANSWER #{count} at turn {entry.get('turn')} "
                f"(score={entry.get('score')}, method={entry.get('method')}) - flagged, interview continues")
    return count


def _compute_speaker_embedding(audio_bytes):
    """Compute Resemblyzer 256-dim embedding from audio bytes. Returns numpy array or None.
    Skips audio shorter than SPEAKER_MIN_AUDIO_SEC for reliability."""
    try:
        from resemblyzer import preprocess_wav
        np_audio, _ = _to_wav16k(audio_bytes)
        # Skip short audio — Resemblyzer needs 3+ seconds for reliable embeddings
        duration_sec = len(np_audio) / 16000
        if duration_sec < SPEAKER_MIN_AUDIO_SEC:
            log.info(f"[SpeakerVerify] Skipping short audio ({duration_sec:.1f}s < {SPEAKER_MIN_AUDIO_SEC}s)")
            return None
        # Cap how much audio actually gets embedded — the first
        # SPEAKER_MAX_AUDIO_SEC seconds is plenty for a reliable voiceprint,
        # and keeps embedding time/cost independent of how long the
        # candidate's answer runs.
        max_samples = int(SPEAKER_MAX_AUDIO_SEC * 16000)
        if len(np_audio) > max_samples:
            np_audio = np_audio[:max_samples]
        encoder = _get_resemblyzer_encoder()
        processed = preprocess_wav(np_audio)
        embedding = encoder.embed_utterance(processed)
        return embedding
    except Exception as e:
        log.error(f"[SpeakerVerify] Embedding error: {e}")
        return None


def _verify_speaker_background(audio_bytes, session, turn):
    """Speaker verification via Resemblyzer, run off the request thread.

    Turn 1 establishes the reference (from the LMS- or lobby-supplied sample if
    there is one, otherwise from this turn's audio); later turns are scored
    against it and a cosine below SPEAKER_VERIFY_THRESHOLD ends the interview."""
    import numpy as np, base64
    sid = session.get("id", "?")[:8]

    try:
        if session.get("phase") == "ended":
            return

        current_emb = _compute_speaker_embedding(audio_bytes)
        if current_emb is None:
            return

        stored_ref = _speaker_ref(session)
        if stored_ref is None:
            voice_ref = session.get("user_voice_ref")
            if voice_ref:
                if isinstance(voice_ref, str):
                    voice_ref = base64.b64decode(voice_ref)
                ref_emb = _compute_speaker_embedding(voice_ref)
                if ref_emb is None:
                    # A reference exists but will not embed (too short, or ffmpeg
                    # failed). Do NOT fall through to enrolling this turn's speaker
                    # as the reference — that silently downgrades the check to
                    # comparing the speaker against themselves, so no mismatch can
                    # ever fire. Leave user_voice_ref in place and retry next turn.
                    log.warning(f"[Resemblyzer] {sid} — reference voice failed to embed; "
                                f"NOT enrolling from turn {turn}, will retry")
                    return
                _set_speaker_ref(session["id"], ref_emb.tolist(),
                                 pops=("user_voice_ref",))  # drop the raw audio
                log.info(f"[Resemblyzer] {sid} — Reference from supplied voice sample")
                score = float(np.dot(ref_emb, current_emb) /
                              (np.linalg.norm(ref_emb) * np.linalg.norm(current_emb)))
                if score < SPEAKER_VERIFY_THRESHOLD:
                    _terminate_for_speaker_mismatch(
                        session["id"],
                        {"turn": turn, "score": round(score, 4), "ts": time.time(),
                         "vs": "reference_voice"})
                else:
                    _speaker_verified(session["id"], session)
                    log.info(f"[Resemblyzer] {sid} — turn {turn} verified vs reference voice (score={score:.4f})")
                return
            _set_speaker_ref(session["id"], current_emb.tolist())
            log.info(f"[Resemblyzer] {sid} — Reference from turn {turn}")
            return

        ref_emb = np.array(stored_ref)
        score = float(np.dot(ref_emb, current_emb) /
                      (np.linalg.norm(ref_emb) * np.linalg.norm(current_emb)))

        if score < SPEAKER_VERIFY_THRESHOLD:
            _terminate_for_speaker_mismatch(
                session["id"],
                {"turn": turn, "score": round(score, 4), "ts": time.time()})
        else:
            if _speaker_verified(session["id"], session):
                log.info(f"[Resemblyzer] {sid} — turn {turn} verified (score={score:.4f}), mismatch count reset")
            else:
                log.info(f"[Resemblyzer] {sid} — turn {turn} verified (score={score:.4f})")

    except Exception as e:
        log.error(f"[Resemblyzer] {sid} — Error: {e}")


def _should_run_speaker_check(session, turn):
    """Decide whether to run speaker verification on this turn.
    - Skipped entirely if voice_verification_enabled is False
    - Always on turn 1 (to store/verify reference)
    - Random ~40% chance on other turns (to avoid overhead every turn)
    """
    if not RUNTIME_CONFIG.get("voice_verification_enabled", True):
        return False
    if session.get("phase") == "ended":
        return False
    return True


@app.get("/health")
async def health():
    return {"status": "ok"}

@app.get("/api/lobby-config")
async def lobby_config():
    """Public endpoint for lobby to check feature toggles."""
    _sync_runtime_config()
    return {
        "voice_verification_enabled": RUNTIME_CONFIG.get("voice_verification_enabled", True),
    }


@app.get("/api/domains")
async def get_supported_domains():
    """Public endpoint — returns supported interview domains. LMS can call this to validate before launch."""
    return {"domains": [{"key": k, "label": v} for k, v in SUPPORTED_DOMAINS.items()]}


# ── Auth endpoints (matching monolith admin.html) ────────────────────────

@app.post("/api/auth/login")
async def auth_login(data: dict, response: Response):
    if data.get("username") == ADMIN_USER and data.get("password") == ADMIN_PASS:
        token = create_token(ADMIN_USER)
        response.set_cookie("auth_token", token, httponly=True, max_age=28800)
        return {"token": token, "user": ADMIN_USER, "role": "admin"}
    raise HTTPException(401, "Invalid credentials")

@app.post("/api/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie("auth_token")
    return {"ok": True}

@app.get("/api/auth/me")
async def auth_me(request: Request):
    token = request.cookies.get("auth_token")
    if not token:
        cred = request.headers.get("Authorization", "")
        if cred.startswith("Bearer "): token = cred[7:]
    if not token: raise HTTPException(401)
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        username = payload["sub"]
        role = payload.get("role", "admin")
        return {"user": username, "username": username, "role": role}
    except: raise HTTPException(401)

@app.post("/api/login")
async def login(data: dict, response: Response):
    return await auth_login(data, response)


# ── LMS Integration ──────────────────────────────────────────────────────

def _extract_resume_text(content: bytes, filename: str) -> str:
    """Extract text from resume file (PDF/DOCX/TXT). Reuses parse-resume logic."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "txt"
    text = ""

    if ext == "pdf":
        if not content.startswith(b"%PDF-"):
            raise HTTPException(400, "Not a valid PDF.")
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                tmp.write(content); tmp_path = tmp.name
            try:
                import pdfplumber
                with pdfplumber.open(tmp_path) as pdf:
                    for page in pdf.pages:
                        text += (page.extract_text() or "") + "\n"
            except Exception:
                pass
            if not text.strip():
                try:
                    import fitz
                    textract_client = boto3.client("textract",
                        region_name=os.getenv("AWS_DEFAULT_REGION", "us-east-1"))
                    doc = fitz.open(tmp_path)
                    for i in range(min(len(doc), 3)):
                        single = fitz.open()
                        single.insert_pdf(doc, from_page=i, to_page=i)
                        resp = textract_client.analyze_document(
                            Document={"Bytes": single.tobytes()}, FeatureTypes=["LAYOUT"])
                        single.close()
                        text += "\n".join(b["Text"] for b in resp.get("Blocks", []) if b["BlockType"] == "LINE") + "\n"
                    doc.close()
                except Exception:
                    pass
        finally:
            if tmp_path:
                try: os.unlink(tmp_path)
                except: pass
    elif ext in ("docx", "doc"):
        import docx2txt
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
            tmp.write(content); tmp_path = tmp.name
        text = docx2txt.process(tmp_path)
        os.unlink(tmp_path)
    else:
        text = content.decode("utf-8", errors="ignore")

    return text.strip()


def _name_words(name: str) -> set:
    """Lower-case words of 2+ letters in a name, split on anything that isn't a letter."""
    return {w for w in re.findall(r"[^\W\d_]+", (name or "").lower()) if len(w) >= 2}


def _launch_reject(status: int, reason: str, message: str):
    """Raise an HTTPException with a structured JSON body so the LMS can parse
    both a machine-readable reject_reason and a human-readable message."""
    raise HTTPException(status, detail={"reject_reason": reason, "message": message})


@app.post("/api/lms/launch")
async def lms_launch(
    request: Request,
    name: str = Form(...),
    email: str = Form(...),
    domain: str = Form("physical_design"),
    resume: UploadFile = File(...),
    user_face: UploadFile = File(...),
    user_voice: UploadFile = File(...),
    callback_url: str = Form(""),
    batch_name: str = Form(""),
    slot_start: str = Form(""),
    interview_type: str = Form("technical"),
):
    """LMS calls this to create a session and return the interview URL.

    REQUIRED fields:
    - name: Candidate's full name
    - email: Candidate's email address
    - resume: Résumé file (PDF/DOCX, max 5MB)
    - user_face: Face photo (JPG/PNG, max 5MB) — the reference the start gate and
      the per-minute compare loop check the live camera against
    - user_voice: Voice sample (audio, max 10MB, at least SPEAKER_MIN_AUDIO_SEC
      seconds of speech) — the reference speaker verification scores each answer
      against

    Both references are required because there is no lobby: the candidate goes
    straight to the interview, so a missing one cannot be collected later and the
    corresponding anti-cheat check would silently do nothing all interview.

    OPTIONAL fields:
    - domain: Interview domain (default: physical_design)
    - callback_url: LMS callback URL (deprecated)
    - batch_name: Group label for batch-wise result aggregation
    - slot_start: Booked slot start time (ISO 8601, e.g. 2026-12-02T15:00:00+05:30, or epoch
      seconds; no timezone = IST). The interview ends at slot_start + session minutes, so a
      student who starts 10 minutes late in a 30-minute slot gets 20 minutes. Refused when
      fewer than 5 minutes of the slot are left. Without it: the full session minutes.
    - interview_type: "technical" (default) or "hr". An HR interview has its own length, limit
      and pass mark (admin settings) and is stored with mode "hr".

    Each part must be sent as a multipart FILE part with a filename. A plain form
    field containing base64 is rejected as "Expected UploadFile, received: str".
    """
    api_key = request.headers.get("X-API-Key", "")
    if not LMS_API_KEY or api_key != LMS_API_KEY:
        _launch_reject(401, "invalid_api_key", "Invalid or missing API key.")

    mode = _parse_interview_type(interview_type)
    if not mode:
        _launch_reject(400, "invalid_interview_type",
                       f"interview_type '{interview_type}' is not valid. Use 'technical' or 'hr'.")

    interview_count, interview_limit = _interview_usage(email, mode)
    if interview_count >= interview_limit:
        _launch_reject(403, "interview_limit_reached",
                       f"Interview limit reached. User has completed {interview_count} of "
                       f"{interview_limit} allowed interviews.")

    # Booked slot: the interview ends when the slot ends, not session-minutes after a late start.
    now = time.time()
    try:
        slot_ts = _parse_slot_start(slot_start)
    except ValueError:
        _launch_reject(400, "invalid_slot_start",
                       f"slot_start '{slot_start}' is not a valid time. Use ISO 8601 (e.g. 2026-12-02T15:00:00+05:30) or epoch seconds.")
    ends_at = None
    if slot_ts is not None:
        # never longer than the session minutes (an early start gets the normal length)
        ends_at = min(slot_ts, now) + _session_max_sec(mode)
        if ends_at - now < SLOT_MIN_REMAINING_SEC:
            _launch_reject(400, "slot_time_over",
                           f"This interview slot has {max(0, int((ends_at - now) // 60))} minutes left, "
                           f"less than the {SLOT_MIN_REMAINING_SEC // 60} minutes needed. Please book a new slot.")

    log.info(f"[LMS-Launch] email={email} domain_raw='{domain}' name='{name}' slot_start='{slot_start}'"
             + (f" -> {round((ends_at - now) / 60, 1)} min" if ends_at else ""))
    domain = domain.strip().lower().replace(" ", "_").replace("-", "_")
    domain = DOMAIN_ALIASES.get(domain, domain)
    if domain not in SUPPORTED_DOMAINS:
        _launch_reject(400, "unsupported_domain",
                       f"Unsupported domain: '{domain}'. Supported domains: {list(SUPPORTED_DOMAINS.keys())}")

    content = await resume.read()
    if len(content) > 5_000_000:
        _launch_reject(413, "resume_too_large", "Resume too large. Maximum allowed size is 5 MB.")
    text = _extract_resume_text(content, resume.filename or "resume.pdf")
    if not text:
        _launch_reject(400, "resume_unreadable", "Could not extract text from the resume. Please upload a valid PDF or DOCX file.")

    parsed = parse_resume(text)
    if not parsed or not parsed.get("candidate_name"):
        log.error(f"[LMS] Resume parsing failed after 3 attempts (name={name}, email={email})")
        _launch_reject(422, "resume_parse_failed", "Could not parse the resume after multiple attempts. Please re-upload a clearer resume.")
    if not parsed.get("is_resume", True) is True:
        log.warning(f"[LMS] Document rejected — not a resume (name={name}, email={email})")
        _launch_reject(400, "not_a_resume", "The uploaded document is not a resume. Please upload a valid resume/CV.")

    # ── Resume name mismatch check ─────────────────────────────────────────
    # Words of 2+ letters, split on anything that isn't a letter, so 'D.Barhan' matches
    # 'DUDEKULA BARHAN' on 'barhan'; a shared initial alone is not a match.
    resume_name = _name_words(parsed.get("candidate_name", ""))
    lms_name = _name_words(name)
    if resume_name and lms_name:
        overlap = resume_name & lms_name
        if not overlap:
            r_display = parsed.get("candidate_name", "")
            log.warning(f"[LMS] Resume name mismatch: resume='{r_display}' vs LMS='{name}' (email={email})")
            _launch_reject(400, "resume_name_mismatch",
                           f"The resume belongs to '{r_display}', but the interview is for '{name}'. "
                           "Please upload the correct resume.")

    parsed["candidate_name"] = name
    parsed["email"] = email
    # Capture the candidate's OWN detected specialization BEFORE the LMS role domain
    # overwrites it, so the start gate can flag a clear domain mismatch (see
    # _domain_mismatch). The interview itself still runs for the LMS role domain.
    cand_domain = DOMAIN_ALIASES.get(parsed.get("domain", ""), parsed.get("domain", ""))
    if cand_domain in SUPPORTED_DOMAINS and cand_domain != domain:
        parsed["candidate_domain"] = cand_domain
        log.info(f"[DomainGate] LMS domain mismatch: résumé={cand_domain} vs role={domain}")
    parsed["domain"] = domain
    parsed["resume_text"] = text[:3000]

    # ── Voice reference (REQUIRED) ──────────────────────────────────────────
    # File(...) makes it mandatory, but a part sent without a filename still
    # arrives as an empty UploadFile, so check explicitly.
    log.info(f"[LMS] user_voice: {user_voice}, filename: {getattr(user_voice, 'filename', None) if user_voice else None}")
    if not user_voice or not user_voice.filename:
        _launch_reject(400, "voice_missing", "Voice sample is required. Please record a voice sample for speaker verification.")
    voice_bytes = await user_voice.read()
    if len(voice_bytes) == 0:
        _launch_reject(400, "voice_empty", "Voice sample is empty. Please record a valid voice sample.")
    if len(voice_bytes) > 10_000_000:
        _launch_reject(413, "voice_too_large", "Voice file too large. Maximum allowed size is 10 MB.")
    # Reject a sample the embedder would silently refuse. There is no lobby to
    # re-record in, so this is the only voice reference the session will ever get:
    # _compute_speaker_embedding returns None below SPEAKER_MIN_AUDIO_SEC, which
    # leaves no reference at all and makes speaker verification a no-op for the
    # whole interview. Reject only when the clip is positively measured as too
    # short — if our own conversion fails, warn and accept rather than blocking
    # every launch on broken ffmpeg.
    try:
        _np_audio, _ = _to_wav16k(voice_bytes)
        voice_duration_sec = len(_np_audio) / 16000
    except Exception as e:
        voice_duration_sec = None
        log.warning(f"[LMS] Could not measure voice duration: {e}")
    if voice_duration_sec is not None and voice_duration_sec < SPEAKER_MIN_AUDIO_SEC:
        _launch_reject(400, "voice_too_short",
                       f"Voice sample is too short ({voice_duration_sec:.1f}s). "
                       f"At least {SPEAKER_MIN_AUDIO_SEC:.0f} seconds of speech is required for speaker verification.")
    _dur = f", {voice_duration_sec:.1f}s" if voice_duration_sec is not None else ""
    log.info(f"[LMS] Received voice: {user_voice.filename} ({len(voice_bytes)} bytes{_dur})")

    # ── Face reference (REQUIRED) ───────────────────────────────────────────
    if not user_face or not user_face.filename:
        _launch_reject(400, "face_missing", "Face photo is required. Please upload a clear face photo for identity verification.")

    face_wearing_glasses = False
    rekog_obs = None  # obs_log entry for the Rekognition call, attached to the session below
    log.info(f"[LMS] user_face: {user_face}, filename: {user_face.filename}")

    # Read and validate face image (REQUIRED)
    face_image_bytes = await user_face.read()
    if len(face_image_bytes) > 5_000_000:
        _launch_reject(413, "face_too_large", "Face image too large. Maximum allowed size is 5 MB.")
    if len(face_image_bytes) == 0:
        _launch_reject(400, "face_empty", "Face image is empty. Please upload a valid image file.")

    log.info(f"[LMS] Received face: {user_face.filename} ({len(face_image_bytes)} bytes)")

    # Validate with Rekognition: must contain exactly 1 face, detect glasses
    if rekognition_client:
        try:
            _rk_t0 = time.time()
            resp = rekognition_client.detect_faces(
                Image={"Bytes": face_image_bytes},
                Attributes=["ALL"]
            )
            # Record the Rekognition cost so it lands in the session's obs_log
            rekog_obs = _obs_entry("Rekognition", "aws-rekognition-detect-faces",
                                   round((time.time() - _rk_t0) * 1000),
                                   cost_usd=_REKOGNITION_COST_PER_IMAGE)
            faces = resp.get("FaceDetails", [])
            if len(faces) == 0:
                _launch_reject(400, "no_face_in_photo", "No face detected in the uploaded photo. Please upload a clear, front-facing photo with good lighting.")
            if len(faces) > 1:
                _launch_reject(400, "multiple_faces_in_photo", "Multiple faces detected in the photo. Please upload a photo with only one person visible.")
            # Check glasses
            face = faces[0]
            glasses_info = face.get("Eyeglasses", {})
            face_wearing_glasses = glasses_info.get("Value", False) and glasses_info.get("Confidence", 0) > 80
            log.info(f"[FaceID] LMS glasses detected: {face_wearing_glasses} (confidence={glasses_info.get('Confidence', 0):.1f}%)")
        except HTTPException:
            raise
        except Exception as e:
            log.error(f"[FaceID] LMS face detection failed: {e}")
            _launch_reject(500, "face_detection_error", f"Face detection service encountered an error. Please try again. Details: {e}")
    else:
        # No Rekognition client - still accept the image but warn
        log.warning("[FaceID] AWS Rekognition not configured - skipping face validation")

    # Save to DB (permanent face reference by email)
    database.save_face_reference(email, face_image_bytes, 0, wearing_glasses=face_wearing_glasses)
    log.info(f"[FaceID] LMS: registered face for {email} ({len(face_image_bytes)} bytes, glasses={face_wearing_glasses})")

    sid = secrets.token_hex(8)
    session = {
        "id": sid, "mode": mode, "resume": parsed, "phase": "greeting",
        "turn": 0, "conversation": [], "started_at": time.time(),
        "difficulty_level": 1, "lms_source": True,
        "batch_name": batch_name.strip(),
    }
    if ends_at:
        session["slot_start"] = slot_ts
        session["ends_at"] = ends_at
    if rekog_obs:
        session.setdefault("obs_log", []).append(rekog_obs)
    import base64
    # LMS now reads results directly from the DB (lms_interview_results view).
    # callback_url is no longer used for new sessions.
    # Both references are validated above, so both are always present here.
    session["user_voice_ref"] = base64.b64encode(voice_bytes).decode("ascii")
    # Store only a flag - actual face loaded from face_references table by email
    # This avoids storing ~67KB base64 duplicate in every session
    session["has_face_ref"] = True
    session["face_ref_glasses"] = face_wearing_glasses

    # DatabaseSessions.__setitem__ already writes Postgres then refreshes Redis, so the
    # session survives a restart between launch and the candidate opening the link.
    sessions[sid] = session

    # Straight to the interview — the LMS collects résumé, face and voice up front and
    # runs its own mic/camera check, so there is no lobby step. The interview page is
    # self-contained: it reads session_id from the URL, starts its own camera, and
    # posts a live frame to /api/start-interview, which is where the face gate runs.
    #
    # No token in the URL: the lms_launch JWT this used to carry was never validated
    # anywhere (the only jwt.decode sites are admin auth and type="share"), and its
    # 30-minute expiry contradicted the one-hour session window anyway. The window is
    # enforced by the stale sweeper, which ends any session more than
    # STALE_SESSION_SEC old measured from started_at.
    host = request.headers.get("host", request.base_url.hostname)
    scheme = request.headers.get("x-forwarded-proto", "https")
    launch_url = f"{scheme}://{host}/interview?session_id={sid}"

    log.info(f"[LMS] Launch session {sid[:8]} for {name} ({email}), domain={domain}, mode={mode}, "
             f"batch={batch_name!r} — face + voice references registered")

    # If request wants JSON (API call), return JSON; otherwise redirect to the interview
    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        return {
            "session_id": sid, "launch_url": launch_url, "resume": parsed,
            "interview_type": "hr" if mode == hr_interview.MODE else "technical",
            "interview_number": interview_count + 1,
            "max_interviews": interview_limit,
            "interviews_remaining": interview_limit - interview_count - 1,
        }

    from starlette.responses import RedirectResponse
    return RedirectResponse(launch_url, status_code=303)


def _lms_callback(session, retries=3):
    """POST evaluation results back to LMS callback URL with retry."""
    url = session.get("lms_callback_url")
    if not url:
        return
    evaluation = session.get("evaluation", {})
    resume = session.get("resume", {})
    anticheat_raw = session.get("anticheat_log", [])
    if isinstance(anticheat_raw, list):
        face_mismatch_count = sum(1 for e in anticheat_raw if e.get("event_type") in ("face_comparison", "no_face_detected", "face_mismatch", "camera_off"))
        tab_switch_count = sum(1 for e in anticheat_raw if e.get("event_type") == "tab_switch")
        ai_detection_flags = sum(1 for e in anticheat_raw if e.get("event_type") == "ai_detection")
    else:
        face_mismatch_count = anticheat_raw.get("face_mismatch_count", 0)
        tab_switch_count = anticheat_raw.get("tab_switch_count", 0)
        ai_detection_flags = anticheat_raw.get("ai_detection_flags", 0)
    per_q = evaluation.get("per_question_scores") or evaluation.get("per_question", [])
    if not isinstance(per_q, list):
        per_q = []

    payload = {
        "event": "interview_completed",
        "session_id": session.get("id"),
        "student": {
            "email": resume.get("email", ""),
            "name": resume.get("candidate_name", ""),
            "domain": resume.get("domain", ""),
            "level": resume.get("level", ""),
        },
        "result": {
            "status": evaluation.get("status", "error"),
            "overall_score": evaluation.get("overall_score"),
            "communication_score": evaluation.get("communication_score"),
            "recommendation": evaluation.get("recommendation", ""),
            "verdict": evaluation.get("verdict", ""),
            "level_fit": evaluation.get("level_fit", ""),
            "grade": evaluation.get("grade", ""),
            "trajectory": evaluation.get("trajectory", ""),
            "summary": evaluation.get("summary", ""),
            "strengths": evaluation.get("strengths", []),
            "weaknesses": evaluation.get("weaknesses", []),
            "topic_scores": evaluation.get("topic_scores", {}),
            "questions_answered": evaluation.get("answered", 0),
        },
        "integrity": {
            "ai_detection_flags": ai_detection_flags,
            "face_mismatch_count": face_mismatch_count,
            "voice_mismatch_count": session.get("speaker_mismatch_count", 0),
            "tab_switch_count": tab_switch_count,
            "trust_score": None,
        },
        "questions": [
            {
                "turn": i + 1,
                "question": entry.get("question", ""),
                "answer": entry.get("answer", ""),
                "topic": entry.get("topic", ""),
                "difficulty": entry.get("difficulty", ""),
                "is_followup": entry.get("is_followup", False),
                "score": (per_q[i].get("score") or per_q[i].get("rating"))
                         if i < len(per_q) and isinstance(per_q[i], dict) else None,
                "feedback": per_q[i].get("feedback", "")
                            if i < len(per_q) and isinstance(per_q[i], dict) else "",
            }
            for i, entry in enumerate(session.get("conversation", []))
            if entry.get("answer")
        ],
        "timestamps": {
            "started_at": session.get("started_at"),
            "completed_at": evaluation.get("ts"),
            "duration_sec": round(evaluation.get("ts", 0) - session.get("started_at", 0))
                           if evaluation.get("ts") and session.get("started_at") else None,
        },
    }

    for attempt in range(1, retries + 1):
        try:
            resp = http_requests.post(url, json=payload,
                                      headers={"X-API-Key": LMS_API_KEY,
                                               "Content-Type": "application/json"},
                                      timeout=15)
            log.info(f"[LMS] Callback to {url} — {resp.status_code}")
            if resp.status_code < 500:
                return
        except Exception as e:
            log.error(f"[LMS] Callback attempt {attempt}/{retries} failed: {e}")
        if attempt < retries:
            time.sleep(2 ** attempt)


# ── Resume Parsing ───────────────────────────────────────────────────────

@app.post("/api/parse-resume")
def parse_resume_endpoint(file: UploadFile = File(...)):
    content = file.file.read()
    if len(content) > 5_000_000:
        raise HTTPException(413, "File too large. Max 5MB.")
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else "txt"

    if ext == "pdf":
        if not content.startswith(b"%PDF-"):
            raise HTTPException(400, "Not a valid PDF.")
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                tmp.write(content); tmp_path = tmp.name
            text = ""
            t0_pdf = time.time()
            log.info(f"[Resume] PDF upload: {len(content)} bytes, file={file.filename}")
            # Try pdfplumber first (text-based PDFs)
            try:
                import pdfplumber
                with pdfplumber.open(tmp_path) as pdf:
                    for page in pdf.pages:
                        text += (page.extract_text() or "") + "\n"
                if text.strip():
                    log.info(f"[Resume] pdfplumber extracted {len(text.strip())} chars ({round((time.time()-t0_pdf)*1000)}ms)")
            except Exception as e:
                log.error(f"[Resume] pdfplumber failed: {e}")
            # Amazon Textract for scanned/image PDFs — send page-by-page as single-page PDFs
            if not text.strip():
                try:
                    import fitz  # PyMuPDF — split pages
                    textract_client = boto3.client("textract",
                        region_name=os.getenv("AWS_DEFAULT_REGION", "us-east-1"))
                    doc = fitz.open(tmp_path)
                    num_pages = min(len(doc), 3)  # max 3 pages for resume
                    for i in range(num_pages):
                        single = fitz.open()
                        single.insert_pdf(doc, from_page=i, to_page=i)
                        pdf_bytes = single.tobytes()
                        single.close()
                        resp = textract_client.analyze_document(
                            Document={"Bytes": pdf_bytes},
                            FeatureTypes=["LAYOUT"])
                        lines = [b["Text"] for b in resp.get("Blocks", []) if b["BlockType"] == "LINE"]
                        text += "\n".join(lines) + "\n"
                        log.info(f"[Resume] Textract page {i+1}/{num_pages}: {len(lines)} lines ({len(pdf_bytes)//1024}KB)")
                    doc.close()
                    if text.strip():
                        log.info(f"[Resume] Textract extracted {len(text.strip())} chars ({round((time.time()-t0_pdf)*1000)}ms)")
                    else:
                        log.info(f"[Resume] Textract returned 0 chars")
                except Exception as e:
                    log.error(f"[Resume] Textract failed: {e}")
        except Exception as e:
            log.error(f"[Resume] PDF parse error: {e}")
            raise HTTPException(400, "Failed to parse PDF")
        finally:
            if tmp_path:
                try: os.unlink(tmp_path)
                except: pass
    elif ext in ("docx", "doc"):
        try:
            import docx2txt
            with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
                tmp.write(content); tmp_path = tmp.name
            text = docx2txt.process(tmp_path)
            os.unlink(tmp_path)
        except Exception as e:
            log.error(f"[Resume] DOCX parse error: {e}")
            raise HTTPException(400, "Failed to parse DOCX")
    else:
        text = content.decode("utf-8", errors="ignore")

    if not text.strip():
        return {"is_vlsi_suitable": False, "rejection_reason": "Could not read resume file."}

    parsed = parse_resume(text)
    if not parsed.get("is_resume", True) is True:
        log.warning(f"[Resume] Document rejected — not a resume")
        return JSONResponse({"is_vlsi_suitable": False, "rejection_reason": "The uploaded document is not a resume. Please upload a valid resume/CV."})
    parsed["is_vlsi_suitable"] = True
    parsed["resume_text"] = text[:3000]
    return JSONResponse(parsed)


# ── Session Management ───────────────────────────────────────────────────

@app.post("/api/create-session")
async def create_session_endpoint(
    resume_text: str = Form(""),
    mode: str = Form("mock"),
    domain: str = Form("physical_design"),
    user_voice: UploadFile = File(None),
    face_ref_b64: str = Form(""),
    face_ref_glasses: str = Form("0"),
):
    resume = {}
    if resume_text:
        # Frontend sends JSON.stringify(parsedResume) — try to use it directly
        try:
            resume = json.loads(resume_text)
        except (json.JSONDecodeError, TypeError):
            # Raw text — parse it
            resume = parse_resume(resume_text)
    if not resume.get("domain"):
        resume["domain"] = domain
    resume["domain"] = DOMAIN_ALIASES.get(resume["domain"], resume["domain"])
    if resume["domain"] not in SUPPORTED_DOMAINS:
        resume["domain"] = "physical_design"  # fallback for direct sessions

    user_email = resume.get("email")
    if user_email:
        interview_count, interview_limit = _interview_usage(user_email, mode)
        if interview_count >= interview_limit:
            raise HTTPException(403, f"Interview limit reached. You have completed {interview_count} of {interview_limit} allowed interviews.")

    sid = secrets.token_hex(8)
    session = {
        "id": sid, "mode": mode, "resume": resume, "phase": "greeting",
        "turn": 0, "conversation": [], "started_at": time.time(),
        "difficulty_level": 1,
    }

    # Store voice reference for speaker verification (base64 for JSON/DB safety)
    if user_voice and user_voice.filename:
        voice_bytes = await user_voice.read()
        if len(voice_bytes) > 1000:
            import base64
            session["user_voice_ref"] = base64.b64encode(voice_bytes).decode("ascii")
            log.info(f"[Voice] Stored reference voice for session {sid} ({len(voice_bytes)} bytes)")

    # Face reference for the start-gate + per-minute compare. Prefer the face captured
    # THIS session (passed from the lobby) so the gate always compares the live camera
    # against today's reference — never a stale DB reference by email (which caused the
    # real candidate to be rejected). Fall back to the DB reference only if no fresh
    # capture was provided.
    candidate_email = resume.get("email", "")
    if ANTICHEAT_FEATURES.get("face_comparison", {}).get("enabled", True):
        if face_ref_b64:
            session["has_face_ref"] = True
            session["face_ref_glasses"] = (face_ref_glasses == "1")
            # Save/refresh the stored reference in DB so it's available for verification
            if candidate_email:
                try:
                    database.save_face_reference(candidate_email, base64.b64decode(face_ref_b64),
                                                 0, wearing_glasses=(face_ref_glasses == "1"))
                    log.info(f"[FaceID] Saved fresh session face capture for {candidate_email} (glasses={face_ref_glasses=='1'})")
                except Exception as e:
                    log.error(f"[FaceID] Failed to save reference for {candidate_email}: {e}")
        elif candidate_email:
            face_bytes, face_conf, face_glasses = database.get_face_reference(candidate_email)
            if face_bytes:
                session["has_face_ref"] = True
                session["face_liveness_confidence"] = face_conf
                session["face_ref_glasses"] = face_glasses
                log.info(f"[FaceID] No fresh capture; using stored reference for {candidate_email} (confidence={face_conf:.1f}%, glasses={face_glasses})")

    sessions[sid] = session

    interview_info = {}
    if user_email:
        interview_info = {
            "interview_number": interview_count + 1,
            "max_interviews": interview_limit,
            "interviews_remaining": interview_limit - interview_count - 1,
        }

    return {"session_id": sid, "resume": resume, **interview_info}


@app.post("/api/session/voice-ref")
async def set_session_voice_ref(session_id: str = Form(...), user_voice: UploadFile = File(...)):
    """Attach a lobby-recorded voice sample to a session that already exists.

    An LMS launch creates the session up front, so the lobby skips /api/create-session
    and a sample recorded there had no upload path at all. Without this the reference
    never reaches the server and speaker verification falls through to enrolling
    whoever speaks first (main.py _verify_speaker_background), which means
    an impostor is enrolled as themselves and can never mismatch."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")
    # Never overwrite an established reference — an LMS-supplied sample or an
    # already-enrolled embedding is the stronger one and must win.
    if session.get("user_voice_ref") or _speaker_ref(session) is not None:
        return {"ok": True, "skipped": True, "reason": "reference_already_set"}
    voice_bytes = await user_voice.read()
    if len(voice_bytes) > 10_000_000:
        raise HTTPException(413, "Voice file too large. Max 10MB.")
    if len(voice_bytes) <= 1000:
        raise HTTPException(400, "Voice sample too short.")
    session["user_voice_ref"] = base64.b64encode(voice_bytes).decode("ascii")
    sessions[session_id] = session
    log.info(f"[Voice] Stored lobby voice reference for session {session_id[:8]} ({len(voice_bytes)} bytes)")
    return {"ok": True}


@app.post("/api/start-interview")
def start_interview(data: dict):
    _sync_runtime_config()
    sid = data.get("session_id")
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, detail={"reject_reason": "session_not_found",
                                         "message": "Interview session not found. The session may have expired or been ended. Please launch a new interview."})

    # One-time concept tagging of this student's older interviews (background, never blocks).
    if session.get("resume", {}).get("email"):
        threading.Thread(target=_fill_missing_concepts,
                         args=(session["resume"]["email"], sid), daemon=True).start()

    # ── Non-VLSI resume gate ─────────────────────────────────────────────────
    resume_data = session.get("resume", {})
    detected_domain = resume_data.get("candidate_domain") or resume_data.get("domain", "")
    if detected_domain not in SUPPORTED_DOMAINS:
        log.info(f"[DomainGate] Session {sid[:8]}: resume domain='{detected_domain}' is not a supported VLSI domain — blocking")
        closing = ("Your resume does not appear to be related to VLSI or the assigned interview domain. "
                    "Please upload a VLSI-related resume and try again.")
        session["phase"] = "ended"
        session["end_reason"] = "non_vlsi_resume"
        audio, _ = synthesize_speech(closing)
        return {
            "question": closing, "question_type": "ended",
            "turn": 0, "phase": "ended", "audio": audio,
            "difficulty": "basic", "should_end": True,
            "reject_reason": "non_vlsi_resume",
            "end_reason": "non_vlsi_resume",
            "resume": resume_data, "timing": {"tts_ms": 0},
        }

    # ── Domain mismatch gate ──────────────────────────────────────────────
    mismatch = _domain_mismatch(session)
    if mismatch:
        cand, role = mismatch
        c = SUPPORTED_DOMAINS.get(cand, cand.replace("_", " "))
        r = SUPPORTED_DOMAINS.get(role, role.replace("_", " "))
        log.info(f"[DomainGate] Session {sid[:8]}: résumé={cand} vs LMS={role} — BLOCKING interview")
        closing = (f"Your resume indicates your background is in {c}, but this interview "
                   f"is for a {r} role. Since the domains do not match, we cannot proceed "
                   f"with this interview. Please contact your administrator to assign the "
                   f"correct interview domain.")
        session["phase"] = "ended"
        session["end_reason"] = "domain_mismatch"
        _record_mismatch_evaluation(session, cand, role)
        sessions[sid] = session
        audio, _ = synthesize_speech(closing)
        return {
            "question": closing, "question_type": "ended",
            "turn": 0, "phase": "ended", "audio": audio,
            "difficulty": "basic", "should_end": True,
            "reject_reason": "domain_mismatch",
            "end_reason": "domain_mismatch",
            "candidate_domain": c,
            "assigned_domain": r,
            "resume": resume_data, "timing": {"tts_ms": 0},
        }

    # Reloading an ended session must not revive it. The client already refuses to
    # call this when phase == "ended", but the stale sweeper can end a session while
    # the tab sits open, and nothing server-side stopped the next reload from
    # restarting a finished interview. Checked before the face gate so a reload on a
    # finished session doesn't spend a Rekognition call to be told it's over.
    if session.get("phase") == "ended":
        end_reason = session.get("end_reason", "unknown")
        reason_messages = {
            "speaker_verification_failed": "Interview was ended because voice verification failed — the speaker did not match the registered voice.",
            "non_vlsi_resume": "Interview was ended because the resume is not related to VLSI or the assigned domain.",
            "manual": "Interview was ended manually.",
            "stale_session": "Interview session expired due to inactivity.",
            "hard_max": "Interview ended — maximum duration reached.",
            "stop_agent": "Interview was completed by the interviewer.",
        }
        msg = reason_messages.get(end_reason, f"This interview has already ended (reason: {end_reason}).")
        log.info(f"[Resume] Session {sid[:8]}: reload on an ended session ({end_reason}), refusing restart")
        return {
            "question": msg, "question_type": "ended",
            "turn": session.get("turn", 0), "phase": "ended", "audio": None,
            "difficulty": "basic", "should_end": True,
            "reject_reason": f"session_ended_{end_reason}",
            "end_reason": end_reason,
            "resume": session.get("resume", {}), "timing": {"tts_ms": 0},
        }

    # ── Face gate ──────────────────────────────────────────────────────────
    # Verify the live camera frame matches the registered reference BEFORE the
    # interview starts. The interviewer never checks this itself, so the start
    # endpoint owns it. Only enforced when face verification is enabled, a
    # reference face exists for this candidate, and Rekognition is available.
    # Fails OPEN on unexpected AWS errors (the per-minute compare loop still
    # guards the session) but CLOSED on a genuine mismatch / missing frame.
    # This runs for LMS sessions too. An LMS launch only proves the uploaded photo
    # contains exactly one face — it never establishes that the person now at the
    # camera is that person, and LMS sessions are the unproctored ones. Excluding
    # them let an impostor start freely and reach ~3 min of interview before the
    # 60s compare loop accumulated the 3 mismatches needed to terminate.
    if ANTICHEAT_FEATURES.get("face_comparison", {}).get("enabled", True):
        has_face_ref = session.get("has_face_ref", False)

        if has_face_ref and rekognition_client:
            # Load face reference from database by email
            candidate_email = session.get("resume", {}).get("email", "")
            if not candidate_email:
                log.warning(f"[FaceGate] Session {sid[:8]}: no email in resume, skipping face check")
            else:
                face_bytes, _, _ = database.get_face_reference(candidate_email)
                if not face_bytes:
                    log.warning(f"[FaceGate] Session {sid[:8]}: face reference not found in DB for {candidate_email}")
                else:
                    live_b64 = data.get("face_image") or ""
                    if not live_b64:
                        raise HTTPException(428, detail={"reject_reason": "camera_off",
                                                         "message": "Camera is off or no frame was captured. Please enable your camera so we can verify your identity, then try again."})
                    try:
                        _fg_t0 = time.time()
                        resp = rekognition_client.compare_faces(
                            SourceImage={"Bytes": face_bytes},
                            TargetImage={"Bytes": base64.b64decode(live_b64)},
                            SimilarityThreshold=0.0,
                        )
                        # One CompareFaces call per interview start — record its cost.
                        session.setdefault("obs_log", []).append(
                            _obs_entry("Rekognition", "aws-rekognition-compare-faces",
                                       round((time.time() - _fg_t0) * 1000),
                                       cost_usd=_REKOGNITION_COST_PER_IMAGE))
                        matches = resp.get("FaceMatches", [])
                        similarity = matches[0]["Similarity"] if matches else 0.0
                        gate_ok = similarity >= FACE_COMPARE_THRESHOLD
                        session.setdefault("anticheat_log", []).append({
                            "event_type": "face_gate",
                            "turn": 0, "timestamp": time.time(),
                            "metadata": f"start similarity={similarity:.1f}% ok={gate_ok}",
                        })
                        if not gate_ok:
                            log.info(f"[FaceGate] Session {sid[:8]}: start BLOCKED (similarity={similarity:.1f}%)")
                            # Remembered so a following end-session saves the real reason
                            # (face_mismatch) instead of "ended by the student".
                            session["start_blocked"] = "face_mismatch"
                            sessions[sid] = session
                            raise HTTPException(403, detail={"reject_reason": "face_mismatch",
                                                             "message": "Face verification failed — the person on camera does not match the registered photo. "
                                                                        "Make sure the registered candidate is clearly visible and well-lit, then try again."})
                        log.info(f"[FaceGate] Session {sid[:8]}: start verified (similarity={similarity:.1f}%)")
                        session.pop("start_blocked", None)   # a retry passed
                    except HTTPException:
                        raise
                    except rekognition_client.exceptions.InvalidParameterException:
                        raise HTTPException(422, detail={"reject_reason": "no_face_on_camera",
                                                         "message": "No face detected on camera. Make sure your face is clearly visible and well-lit, then try again."})
                    except Exception as e:
                        log.error(f"[FaceGate] compare failed, allowing start: {e}")

    # ── Resume instead of restarting ────────────────────────────────────────
    # A page reload re-enters this endpoint on a session that is already running.
    # Re-greeting would restart the conversation from the top, and stream_answer
    # writes whatever comes back next into conversation[-1]["answer"] — so the
    # candidate's reply to that repeated greeting lands on the question that was
    # actually outstanding, overwriting its real answer. Hand back the question
    # they were on instead. The face gate above has already re-verified them, so a
    # reload costs an identity check rather than the transcript.
    conv = session.get("conversation") or []
    if session.get("phase") == "interview" and conv:
        pending_q = (conv[-1].get("question") or "").strip()
        if pending_q:
            audio, tts_ms = synthesize_speech(pending_q)
            tts_provider = RUNTIME_CONFIG.get("tts_provider", "deepgram")
            session.setdefault("obs_log", []).append(
                _obs_entry("TTS_resume", tts_provider, tts_ms, "success" if audio else "failure",
                           chars=len(pending_q), cost_usd=_calc_tts_cost(tts_provider, len(pending_q))))
            session.setdefault("anticheat_log", []).append({
                "event_type": "interview_resumed",
                "turn": session.get("turn", 0), "timestamp": time.time(),
                "metadata": f"reload at turn {session.get('turn', 0)}",
            })
            sessions[sid] = session
            log.info(f"[Resume] Session {sid[:8]}: reloaded at turn {session.get('turn', 0)} — "
                     f"re-asking pending question, not re-greeting")
            return {
                "question": pending_q, "question_type": "resume", "turn": session.get("turn", 0),
                "phase": "interview", "audio": audio, "difficulty": "basic",
                "should_end": False, "resume": session.get("resume", {}),
                "timing": {"tts_ms": tts_ms},
            }

    greeting = generate_greeting(session)
    audio, tts_ms = synthesize_speech(greeting)
    session["phase"] = "interview"

    # Track greeting TTS cost
    tts_provider = RUNTIME_CONFIG.get("tts_provider", "deepgram")
    session.setdefault("obs_log", []).append(
        _obs_entry("TTS_greeting", tts_provider, tts_ms, "success" if audio else "failure",
                   chars=len(greeting), cost_usd=_calc_tts_cost(tts_provider, len(greeting))))

    sessions[sid] = session

    return {
        "question": greeting, "question_type": "greeting", "turn": session["turn"],
        "phase": session["phase"], "audio": audio, "difficulty": "basic",
        "should_end": False, "resume": session.get("resume", {}),
        "timing": {"tts_ms": tts_ms},
    }


@app.post("/api/transcribe")
def transcribe_endpoint(audio: UploadFile = File(...), session_id: str = Form("")):
    _sync_runtime_config()
    audio_bytes = audio.file.read()
    ext = audio.filename.rsplit(".", 1)[-1] if audio.filename else "webm"
    # Pick the STT prompt by the candidate's domain (from resume).
    session = sessions.get(session_id)
    domain = (session.get("resume", {}).get("domain", "") if session else "") or ""
    audio_duration_ms = _get_audio_duration_ms(audio_bytes, ext)
    transcript, stt_ms, stt_usage = transcribe_audio(audio_bytes, ext, domain=domain)
    stt_model = RUNTIME_CONFIG.get("stt_model", "gpt-4o-mini-transcribe")
    if stt_usage.get("cost_usd"):
        stt_cost = stt_usage["cost_usd"]
    else:
        cost_duration = audio_duration_ms if audio_duration_ms > 0 else stt_ms
        stt_cost = _calc_stt_cost(stt_model, cost_duration)
    if session:
        stt_entry = _obs_entry("STT", stt_model, stt_ms, "success" if transcript else "failure",
                               chars=len(transcript), cost_usd=stt_cost)
        if stt_usage.get("input_tokens"):
            stt_entry["input_tokens"] = stt_usage["input_tokens"]
            stt_entry["output_tokens"] = stt_usage.get("output_tokens", 0)
        session.setdefault("obs_log", []).append(stt_entry)
        # Background speaker verification
        turn = session.get("turn", 0)
        if _should_run_speaker_check(session, turn):
            threading.Thread(
                target=_verify_speaker_background,
                args=(audio_bytes, session, turn),
                daemon=True,
            ).start()
        sessions[session_id] = session

    # If the interview was ended (voice mismatch, face check...), tell the frontend why
    latest = sessions.get(session_id) if session else None
    if latest and latest.get("phase") == "ended":
        out = {"transcript": transcript, "stt_ms": stt_ms, "should_end": True,
               "end_reason": latest.get("end_reason"),
               "end_message": END_MESSAGES.get(latest.get("end_reason"), "This interview has been ended.")}
        if latest.get("speaker_mismatch"):
            out["speaker_mismatch"] = True
        return out
    if session and session.get("speaker_mismatch"):
        return {"transcript": transcript, "stt_ms": stt_ms, "speaker_mismatch": True}
    return {"transcript": transcript, "stt_ms": stt_ms}


@app.post("/api/submit-answer")
def submit_answer(data: dict):
    _sync_runtime_config()
    sid = data.get("session_id")
    answer = data.get("answer", "")
    no_response = bool(data.get("no_response", False))
    session = sessions.get(sid)
    if not session: raise HTTPException(404, "Session not found")

    # Check if interview was already ended (by voice verification or other reasons)
    # Brief wait for background thread to finish if needed
    import time
    for check_attempt in range(3):  # Check 3 times over 0.6 seconds
        current_session = sessions.get(sid)
        if current_session and current_session.get("phase") == "ended":
            end_reason = current_session.get("end_reason", "unknown")
            message = END_MESSAGES.get(end_reason, "This interview has been ended.")
            log.info(f"[Session {sid[:8]}] Detected termination by background thread (reason: {end_reason})")
            return {
                "question": message,
                "question_type": "end", "turn": current_session["turn"], "phase": "ended",
                "audio": "", "difficulty": "basic", "should_end": True,
                "end_reason": end_reason, "end_message": message, **_progress(current_session),
            }
        if check_attempt < 2:  # Don't sleep on last check
            time.sleep(0.2)  # Wait 200ms for background thread

    # Reload session after checks
    session = sessions.get(sid)
    if not session: raise HTTPException(404, "Session not found after reload")

    if session.get("phase") == "ended":
        end_reason = session.get("end_reason", "unknown")
        message = "This interview has been ended."
        if end_reason == "speaker_verification_failed":
            message = "Interview terminated — voice verification failed. Different speaker detected."
        elif end_reason == "ai_answer_detected":
            message = "Interview terminated — your answer was flagged as AI-generated."
        return {
            "question": message,
            "question_type": "end", "turn": session["turn"], "phase": "ended",
            "audio": "", "difficulty": "basic", "should_end": True,
            "end_reason": end_reason, **_progress(session),
        }

    # Check if speaker mismatch was detected in background
    if session.get("speaker_mismatch"):
        _end_interview(session, reason="speaker_verification_failed")
        return {
            "question": "This interview has been ended due to a speaker verification failure.",
            "question_type": "end", "turn": session["turn"], "phase": "ended",
            "audio": "", "difficulty": "basic", "should_end": True,
            "speaker_mismatch": True, **_progress(session),
        }

    t0_total = time.time()
    result = generate_question(session, answer, no_response=no_response)

    # If it's a repeat request, use cached audio if available
    is_repeat = result.get("repeat_question", False)
    if is_repeat:
        # Try to reuse audio from last question (if TTS is expensive)
        audio, tts_ms = synthesize_speech(result["question"])
        log.info(f"[RepeatRequest] Repeating question for session {sid[:8]}")
    else:
        audio, tts_ms = synthesize_speech(result["question"])

    # Store TTS timing + cost (skip for repeat to avoid double-counting)
    if not is_repeat:
        tts_provider = RUNTIME_CONFIG.get("tts_provider", "deepgram")
        session.setdefault("obs_log", []).append(
            _obs_entry("TTS", tts_provider, tts_ms, "success" if audio else "failure",
                       chars=len(result["question"]), cost_usd=_calc_tts_cost(tts_provider, len(result["question"]))))

    if result["should_end"]:
        # Reason already set in generate_question, don't override
        if "end_reason" not in session:
            _end_interview(session, reason="llm_decision")
        save_candidate_session(session)

    # Check if background thread (voice verification) ended the interview
    # Reload from sessions dict to avoid race condition
    current_session = sessions.get(sid)
    if current_session and current_session.get("phase") == "ended":
        # Background thread ended it - don't overwrite with our old copy
        log.warning(f"[Session {sid[:8]}] Interview was ended by background thread (reason: {current_session.get('end_reason')}), preserving that state")
        session = current_session

    sessions[sid] = session

    # Evaluate after the writeback so the eval thread's jsonb_set isn't clobbered.
    if result["should_end"]:
        _evaluate_async(session)

    total_ms = round((time.time() - t0_total) * 1000)
    llm_ms = result.get("llm_ms", 0)
    log.info(f"[Turn {session['turn']}] Total: {total_ms}ms (LLM: {llm_ms}ms + TTS: {tts_ms}ms)")

    # If background thread ended interview, override response
    if session.get("phase") == "ended" and session.get("end_reason") == "speaker_verification_failed":
        return {
            "question": "Interview terminated — voice verification failed. Different speaker detected.",
            "question_type": "end", "turn": session["turn"], "phase": "ended",
            "audio": "", "difficulty": "basic", "should_end": True,
            "end_reason": "speaker_verification_failed", **_progress(session),
        }

    return {
        "question": result["question"], "question_type": "interview",
        "turn": session["turn"], "phase": session["phase"],
        "audio": audio, "difficulty": "basic",
        "should_end": result["should_end"],
        "pause_prompt": result.get("pause_prompt", False),
        "repeat_question": is_repeat,
        **_progress(session),
        "timing": {"llm_ms": llm_ms, "tts_ms": tts_ms, "total_ms": total_ms},
    }


_NUDGE_AUDIO_CACHE = {}

@app.post("/api/nudge-audio")
def nudge_audio(data: dict):
    """Interviewer-voice audio for the no-answer nudge ("please answer the question").
    Voice-only — the UI keeps the current question displayed. Cached per TTS provider
    so a silent candidate doesn't cost a fresh TTS call every time."""
    _sync_runtime_config()
    phrase = "Please answer the question."
    provider = RUNTIME_CONFIG.get("tts_provider", "deepgram")
    key = f"{provider}:{phrase}"
    audio = _NUDGE_AUDIO_CACHE.get(key)
    if audio is None:
        audio, _ms = synthesize_speech(phrase)
        _NUDGE_AUDIO_CACHE[key] = audio
    return {"audio": audio, "phrase": phrase}


@app.post("/api/stream-answer")
def stream_answer(data: dict):
    """SSE endpoint: LLM streams tokens → sentence buffer → TTS per sentence → audio chunks to client."""
    _sync_runtime_config()
    sid = data.get("session_id")
    answer = data.get("answer", "")
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, "Session not found")

    # This is the endpoint the live UI actually answers through (/api/submit-answer is
    # only the fallback), so the speaker check has to be enforced HERE or it does
    # nothing. The check runs in a thread spawned by /api/transcribe and usually lands
    # a second or two later, so poll briefly like /api/submit-answer does.
    from starlette.responses import StreamingResponse
    for _attempt in range(3):
        if session.get("phase") == "ended" or session.get("speaker_mismatch"):
            break
        if _attempt < 2:
            time.sleep(0.2)
            session = sessions.get(sid) or session

    if session.get("speaker_mismatch") or session.get("end_reason") == "speaker_verification_failed":
        if session.get("phase") != "ended":
            _end_interview(session, reason="speaker_verification_failed")
            sessions[sid] = session
        log.warning(f"[Stream] {sid[:8]} — refusing turn, speaker verification failed")
        turn = session.get("turn", 0)

        def mismatch_stream():
            msg = END_MESSAGES["speaker_verification_failed"]
            yield f"data: {json.dumps({'type': 'text', 'content': msg, 'done': True, 'should_end': True, 'speaker_mismatch': True})}\n\n"
            # should_end on the 'done' event is what actually stops the client
            # (voice_agent_ui.html only calls endSession() from this event).
            yield f"data: {json.dumps({'type': 'done', 'turn': turn, 'phase': 'ended', 'should_end': True, 'speaker_mismatch': True, 'end_reason': 'speaker_verification_failed', 'end_message': msg, **_progress(session)})}\n\n"
        return StreamingResponse(mismatch_stream(), media_type="text/event-stream")

    if session.get("phase") == "ended":
        # Ended for some other reason (time limit, stop agent, admin). Streaming another
        # question here would write the session back alive at the end of event_stream().
        end_reason = session.get("end_reason", "unknown")
        log.info(f"[Stream] {sid[:8]} — session already ended ({end_reason}), not continuing")
        turn = session.get("turn", 0)

        def ended_stream():
            msg = END_MESSAGES.get(end_reason, "This interview has been ended.")
            yield f"data: {json.dumps({'type': 'text', 'content': msg, 'done': True, 'should_end': True})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'turn': turn, 'phase': 'ended', 'should_end': True, 'end_reason': end_reason, 'end_message': msg, **_progress(session)})}\n\n"
        return StreamingResponse(ended_stream(), media_type="text/event-stream")

    def event_stream():
        t0 = time.time()

        # "Can you repeat the question?" is not an answer: re-ask the same question
        # without recording it or advancing the turn. Sent as pause_prompt so the
        # client keeps the question on screen and doesn't bump its counter.
        # "Wait a second" works the same way, with a short "take your time" instead.
        reply_kind = "ANSWER"
        if session["conversation"]:
            last_q = session["conversation"][-1].get("question", "")
            reply_kind = classify_reply(last_q, answer, sid, session)
        if reply_kind == "UNCLEAR":
            if _unclear_retry(session):
                sessions[sid] = session   # keep the retry count (this path returns early)
            else:
                reply_kind = "ANSWER"
        if reply_kind in ("REPEAT", "WAIT", "UNCLEAR"):
            spoken = {"REPEAT": last_q, "WAIT": WAIT_REPLY, "UNCLEAR": UNCLEAR_REPLY}[reply_kind]
            log.info(f"[{ {'REPEAT': 'RepeatRequest', 'WAIT': 'WaitRequest', 'UNCLEAR': 'UnclearReply'}[reply_kind] }] "
                     f"{sid[:8]} — \"{answer[:60]}\" → same question")
            audio_bytes = tts_chunk(spoken)
            yield f"data: {json.dumps({'type': 'text', 'content': spoken, 'done': True})}\n\n"
            if audio_bytes:
                yield f"data: {json.dumps({'type': 'audio', 'data': base64.b64encode(audio_bytes).decode()})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'question': last_q, 'turn': session['turn'], 'phase': session['phase'], 'should_end': False, 'pause_prompt': True, 'repeat_question': True, **_progress(session)})}\n\n"
            return

        # Add candidate's answer to history.
        # If the last LLM response was a pause prompt ("go ahead, finish that thought"),
        # append to the existing answer instead of replacing it.
        if session["conversation"]:
            if session.pop("_last_was_pause", False) and session["conversation"][-1].get("answer"):
                session["conversation"][-1]["answer"] += " " + answer
            else:
                session["conversation"][-1]["answer"] = answer
            session["conversation"][-1]["reply_kind"] = reply_kind
            if answer.strip() and not session.get("first_real_answer_at"):
                session["first_real_answer_at"] = time.time()
            turn_idx = len(session["conversation"]) - 1
            threading.Thread(target=detect_ai_answer, args=(session["conversation"][-1]["answer"], session, turn_idx), daemon=True).start()

        # Check auto-end
        should_end, end_msg = _should_end_interview(session)
        if should_end:
            _end_interview(session, reason=_auto_end_reason(session))
            audio_bytes = tts_chunk(end_msg)
            sessions[sid] = session
            _evaluate_async(session)  # hard-limit end returns early — evaluate here too
            yield f"data: {json.dumps({'type': 'text', 'content': end_msg, 'done': True, 'should_end': True})}\n\n"
            if audio_bytes:
                yield f"data: {json.dumps({'type': 'audio', 'data': base64.b64encode(audio_bytes).decode()})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'turn': session['turn'], 'phase': 'ended', **_progress(session)})}\n\n"
            return

        # Build prompt
        messages, followup_nudge = build_interview_prompt(session)
        turn = session["turn"]
        phase = _get_interview_phase(turn)
        topics_covered = _get_topics_covered(session)
        pacing = f"\nPHASE: {phase} | Turn: {turn}"
        if topics_covered and not followup_nudge:
            pacing += f"\nTopics covered: {', '.join(topics_covered)}. Ask about DIFFERENT topics."
        # Ending is owned by the time limit (server-enforced), NOT the interviewer —
        # so the interviewer must never end on its own. It keeps drilling weak answers
        # with follow-ups; the system classifies question type on its own (no tags).
        # Streamed text is spoken immediately, so a repeat can't be caught and retried
        # after generation — tell the model up front what it has already asked.
        if not followup_nudge:
            # This interview's questions, repeated here (closest to the decision) because the
            # model has repeated a question inside one interview. Earlier interviews' questions
            # (all of them, not the last 15) are in QUESTIONS ALREADY ASKED in the steering block.
            _asked = [e["question"] for e in session["conversation"]
                      if e.get("question") and not e.get("is_greeting") and not _is_pause_prompt(e["question"])]
            if _asked:
                pacing += ("\nALREADY ASKED IN THIS INTERVIEW — do NOT ask any of these again, not even "
                           "reworded; pick a new concept:\n"
                           + "\n".join(f"- {q[:150]}" for q in _asked))
            if session.get("_prev_concepts_cache"):
                pacing += ("\nConcepts from earlier interviews (do not reuse for a new topic): "
                           + ", ".join(session["_prev_concepts_cache"]))
            if session.get("_target_this_turn"):
                pacing += (f"\nYour next new question must be on the curriculum sub-topic "
                           f"{session['_target_this_turn']} (see TARGET SUB-TOPIC).")
        pacing += ("\nDo NOT end the interview yourself and do NOT output [END_INTERVIEW] — ending is "
                   "handled for you. Otherwise interview normally: when an answer is vague or hand-wavy "
                   "on something that matters, ask one follow-up to pin it down; otherwise move to a new "
                   "topic. Ask in plain words with no tags or labels.")
        # Hard per-turn length reminder — keeps GPT-4.1-mini / Haiku from rambling.
        pacing += ("\nKeep it short and conversational: a brief acknowledgement, then ONE clear question. "
                   "A scenario may add one short setup sentence. Never stack multiple questions or a long "
                   "multi-part setup into one turn.")
        if hr_interview.is_hr(session):   # the HR prompt already names the one question to ask
            pacing = hr_interview.PACING
        messages.append({"role": "user", "content": answer + pacing})
        if followup_nudge:
            messages.append({"role": "system", "content": followup_nudge})
            log.info(f"[FollowupNudge] INJECTED as final message #{len(messages)} (voice path)")

        # Stream LLM tokens, buffer into sentences
        t0_llm = time.time()
        full_text = ""
        sentence_buffer = ""
        sentence_count = 0
        total_tts_ms = 0
        total_tts_chars = 0
        qgen_model = RUNTIME_CONFIG["qgen_model"]
        input_tokens_est = _estimate_message_tokens(messages, qgen_model)
        _stream_usage = {}   # filled by stream_llm with the real token usage
        stream_error = False
        _VOICE_ONLY_PATTERNS = ["please answer in english", "answer in english", "speak in english",
                                "please speak in english", "please respond in english"]

        _STRIP_TAGS = ["[FOLLOWUP]", "[SCENARIO]", "[END_INTERVIEW]", "[PERSONAL]", "[ABUSIVE]",
                       "[CONCEPT]", "[PROJECT]"]  # last two: invented labels, strip defensively

        def _clean_for_tts(text):
            for tag in _STRIP_TAGS:
                text = text.replace(tag, "")
            return text.strip()

        def _is_voice_only(text):
            return any(p in text.lower().strip().rstrip('.!') for p in _VOICE_ONLY_PATTERNS)

        ack_text = ""     # leading acknowledgement, spoken while the question is generated
        held = []         # question segments, spoken after the repeat check
        try:
            pending_tts = None  # (future, t0_tts, sentence)
            token_hold = []
            voice_only_hold = False
            # Clause-level streaming: break a sentence into clause segments so each is
            # synthesized and shipped as its own audio event (played back-to-back by the
            # client's existing audio queue). First audio starts sooner. Toggle off if
            # the clause boundaries sound choppy.
            _tts_clause_stream = RUNTIME_CONFIG.get("tts_stream_clauses", True)
            _clause_split_done = False  # cap clause splits at ONE per sentence (limits TTS calls/cost)

            def _flush_tts():
                """Wait for pending TTS future and yield audio."""
                nonlocal pending_tts, total_tts_ms, total_tts_chars, sentence_count
                if not pending_tts:
                    return []
                future, t0_t, sent = pending_tts
                pending_tts = None
                audio_bytes = future.result()
                tts_ms = round((time.time() - t0_t) * 1000)
                total_tts_ms += tts_ms
                total_tts_chars += len(sent)
                log.info(f"[Stream] Sentence {sentence_count}: TTS {tts_ms}ms — \"{sent[:50]}...\"")
                if audio_bytes:
                    return [f"data: {json.dumps({'type': 'audio', 'data': base64.b64encode(audio_bytes).decode(), 'tts_ms': tts_ms})}\n\n"]
                return []

            def _emit(sentence):
                """Show + speak one segment (TTS pipelined: previous segment's audio first)."""
                nonlocal pending_tts, sentence_count
                if not _is_voice_only(sentence):
                    ui_text = _clean_for_tts(sentence)
                    if ui_text:
                        yield f"data: {json.dumps({'type': 'token', 'content': ui_text + ' '})}\n\n"
                else:
                    log.info(f"[Stream] Voice-only (hidden from UI): \"{sentence[:60]}\"")
                for evt in _flush_tts():
                    yield evt
                sentence_count += 1
                tts_sentence = _clean_for_tts(sentence)
                if tts_sentence:
                    pending_tts = (_tts_executor.submit(tts_chunk, tts_sentence), time.time(), tts_sentence)

            for token in stream_llm(messages, temperature=0.7, max_tokens=150, usage_out=_stream_usage):
                full_text += token
                sentence_buffer += token
                token_hold.append(token)

                # Segment boundary — end of sentence (or over-long buffer), OR (when
                # clause-streaming is on) ONE clause break per sentence once the buffer
                # is long enough. Capping at a single split keeps first-audio early while
                # limiting extra TTS calls to at most one per sentence.
                _is_sentence_end = bool(re.search(r'[.?!]\s*$', sentence_buffer))
                _seg_boundary = _is_sentence_end or len(sentence_buffer) > 150
                if _tts_clause_stream and not _seg_boundary and not _clause_split_done \
                        and len(sentence_buffer) >= 30 and re.search(r'[,;:—]\s*$', sentence_buffer):
                    _seg_boundary = True
                if _seg_boundary:
                    _clause_split_done = not _is_sentence_end  # set after a mid-sentence split; reset at sentence end
                    sentence = sentence_buffer.strip()
                    sentence_buffer = ""
                    if not sentence:
                        continue
                    token_hold = []
                    # A leading short acknowledgement ("Okay.", "Got it.") is spoken at once;
                    # the question itself is held until the repeat check below has passed.
                    if not held and not ack_text and _is_short_ack(sentence):
                        ack_text = sentence
                        for evt in _emit(sentence):
                            yield evt
                    else:
                        held.append(sentence)

        except Exception as e:
            stream_error = True
            log.error(f"[Stream] LLM streaming error: {e}")
            session.setdefault("obs_log", []).append(
                _obs_entry("LLM_question", qgen_model, round((time.time() - t0_llm) * 1000), "error", error=str(e)))

        # If LLM returned nothing or errored with no text, send a fallback
        if not full_text.strip():
            fallback = "Could you repeat that? I missed what you said."
            full_text = fallback
            yield f"data: {json.dumps({'type': 'token', 'content': fallback})}\n\n"
            audio_bytes = tts_chunk(fallback)
            if audio_bytes:
                yield f"data: {json.dumps({'type': 'audio', 'data': base64.b64encode(audio_bytes).decode(), 'tts_ms': 0})}\n\n"
            log.error(f"[Stream] Empty LLM response — sent fallback (error={stream_error})")

        if sentence_buffer.strip():
            held.append(sentence_buffer.strip())
            sentence_buffer = ""
            token_hold = []

        # Repeat check BEFORE the question is spoken (same rule as the typed path): a question
        # too similar to one already asked (this interview or earlier ones) is regenerated once.
        # Not on a forced follow-up turn, where staying on the same point is the intent.
        _retry_usage = None
        if held and not followup_nudge:
            _cand = " ".join(held)
            _asked_now = [e["question"] for e in session["conversation"]
                          if e.get("question") and not e.get("is_greeting") and not _is_pause_prompt(e["question"])]
            _dup = _question_too_similar(_cand, _asked_now + session.get("_prev_questions_cache", []))
            if _dup and "[END_INTERVIEW]" not in _cand:
                log.warning(f"[DupGuard] {sid[:8]} repeat caught before speaking — retrying. New: "
                            f"\"{_cand[:80]}\" matches: \"{_dup[:80]}\"")
                try:
                    _new, _retry_usage = call_llm(messages + [
                        {"role": "assistant", "content": full_text},
                        {"role": "user", "content": _dup_retry_instruction(session, _dup)
                            + " Reply with ONLY the new question — no acknowledgement."}],
                        temperature=0.9, max_tokens=150)
                    _new = re.sub(r'\*{1,2}([^*]+)\*{1,2}', r'\1', _new or "").strip()
                    if ack_text:   # the acknowledgement was already spoken; don't say a second one
                        _new = re.sub(r"^(okay|ok|alright|all right|right|got it|sure|fine|great)[,.!]?\s+",
                                      "", _new, flags=re.I)
                        _new = _new[:1].upper() + _new[1:]
                    if _new:
                        held = [_new]
                        full_text = (ack_text + " " if ack_text else "") + _new
                except Exception as e:
                    log.warning(f"[DupGuard] retry failed, speaking the original: {e}")
        for _seg in held:
            for evt in _emit(_seg):
                yield evt
        for evt in _flush_tts():
            yield evt

        llm_ms = round((time.time() - t0_llm) * 1000)
        # Use the real usage from the stream (OpenAI or Bedrock, includes cache info), else estimate
        _bu = _stream_usage
        input_tokens_est = _bu.get("input_tokens") or input_tokens_est
        output_tokens_est = _bu.get("output_tokens") or _estimate_tokens(full_text, qgen_model)
        _cache_read = _bu.get("cache_read_input_tokens", 0)
        _cache_create = _bu.get("cache_creation_input_tokens", 0)
        llm_cost = _calc_llm_cost(qgen_model, input_tokens_est, output_tokens_est, _cache_read, _cache_create)
        if _retry_usage:   # the repeat-check regeneration
            input_tokens_est += _retry_usage.get("input_tokens", 0)
            output_tokens_est += _retry_usage.get("output_tokens", 0)
            llm_cost += _retry_usage.get("cost_usd", 0.0)

        # Clean the full text
        question = re.sub(r'\*{1,2}([^*]+)\*{1,2}', r'\1', full_text)
        question = re.sub(r'`([^`]+)`', r'\1', question)
        question = re.sub(r'#{1,3}\s*', '', question).strip()

        # Follow-up / scenario / type are decided by the background classifier now,
        # not the main prompt. Strip any stray classification tags the model emits.
        for _t in ("[FOLLOWUP]", "[SCENARIO]", "[CONCEPT]", "[PROJECT]"):
            question = question.replace(_t, "")
        question = question.strip()
        _turn_target = _commit_reference(session)

        # Check behavior tags
        is_end = False
        if hr_interview.is_hr(session):
            question = hr_interview.mark_abuse(question)
        if "[PERSONAL]" in question and ANTICHEAT_FEATURES.get("behavior_guard", {}).get("enabled", True):
            question = question.replace("[PERSONAL]", "").strip()
        elif "[ABUSIVE]" in question and ANTICHEAT_FEATURES.get("behavior_guard", {}).get("enabled", True):
            question = question.replace("[ABUSIVE]", "").strip()
            _end_interview(session, reason="abusive_behavior")
            is_end = True
            if ANTICHEAT_FEATURES.get("abuse_email_alert", {}).get("enabled", True):
                threading.Thread(target=send_abuse_email, args=(session, answer), daemon=True).start()
        elif "[END_INTERVIEW]" in question:
            # The interview runs until the time limit; a stray end tag does not end it.
            question = question.replace("[END_INTERVIEW]", "").strip()
            log.info(f"[Stream] {sid[:8]} ignored [END_INTERVIEW] — interview runs to the time limit")

        # Pause prompts (e.g. "Take your time", "Go ahead, finish that thought") are
        # NOT new questions. Don't bump turn, don't append to history. The candidate's
        # next answer attaches to the ORIGINAL question.
        is_pause_prompt = _is_pause_prompt(question)
        if is_pause_prompt:
            log.info(f"[Stream] Pause prompt detected — not counting as a turn: \"{question}\"")
            session["_last_was_pause"] = True
        else:
            session.pop("_last_was_pause", None)
            if not is_end:
                _asked_now = [e["question"] for e in session["conversation"]
                              if e.get("question") and not e.get("is_greeting")]
                _dup = _question_too_similar(question, _asked_now + session.get("_prev_questions_cache", []))
                if _dup:
                    log.warning(f"[DupGuard] {sid[:8]} streamed a repeat (already spoken): "
                                f"\"{question[:80]}\" matches \"{_dup[:80]}\"")
            session["conversation"].append(_new_question_entry(session, question, _turn_target, followup_nudge))
            session["turn"] += 1
            # Background jobs (off the hot path): expected points for scoring + follow-up
            # steering, and tag classification (follow-up / scenario / type). Both must be
            # spawned here too — this streaming path is what live interviews use.
            if not is_end:
                resume = session.get("resume", {})
                threading.Thread(target=generate_expected_points,
                                 args=(question, resume.get("domain", "physical_design"),
                                       resume.get("level", "trained_fresher"), session),
                                 daemon=True).start()
                threading.Thread(target=classify_question_tags,
                                 args=(session, question), daemon=True).start()

        # Track LLM cost
        tts_provider = RUNTIME_CONFIG.get("tts_provider", "deepgram")
        tts_cost = _calc_tts_cost(tts_provider, total_tts_chars)
        if not stream_error:
            session.setdefault("obs_log", []).append(
                _obs_entry("LLM_question", qgen_model, llm_ms, "success",
                           input_tokens=input_tokens_est, output_tokens=output_tokens_est, cost_usd=llm_cost,
                           cache_read_tokens=_cache_read, cache_write_tokens=_cache_create))
        # Track TTS cost
        session.setdefault("obs_log", []).append(
            _obs_entry("TTS", tts_provider, total_tts_ms, "success",
                       chars=total_tts_chars, cost_usd=tts_cost))

        if is_end:
            save_candidate_session(session)

        # The speaker-check thread can terminate the session while this turn was
        # streaming. Its write lands in Postgres/Redis; ours would overwrite it and
        # bring the interview back to life. Re-read and keep its verdict.
        latest = sessions.get(sid)
        if latest and latest.get("phase") == "ended" and session.get("phase") != "ended":
            log.warning(f"[Stream] {sid[:8]} — ended by background thread "
                        f"({latest.get('end_reason')}) while streaming, preserving that state")
            session["phase"] = "ended"
            session["end_reason"] = latest.get("end_reason")
            session["end_message"] = latest.get("end_message")
            session["ended_at"] = latest.get("ended_at")
            session["duration_minutes"] = latest.get("duration_minutes")
            for k in ("speaker_mismatch", "speaker_mismatch_count", "speaker_mismatches"):
                if k in latest:
                    session[k] = latest[k]
            is_end = True

        # Save session to DB
        sessions[sid] = session

        # Evaluate after the writeback so the eval thread's jsonb_set isn't clobbered.
        if is_end:
            _evaluate_async(session)

        total_ms = round((time.time() - t0) * 1000)
        log.error(f"[Stream Turn {session['turn']}] Total: {total_ms}ms (LLM: {llm_ms}ms, {sentence_count} TTS chunks, error={stream_error})")

        # Final done event
        yield f"data: {json.dumps({'type': 'done', 'question': question, 'turn': session['turn'], 'phase': session['phase'], 'should_end': is_end, 'pause_prompt': is_pause_prompt, **_progress(session), 'timing': {'llm_ms': llm_ms, 'total_ms': total_ms}})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Anti-cheat terminations decided in the browser. Anything else from the client is
# recorded as "manual" so a client can't write arbitrary end reasons.
CLIENT_END_REASONS = {
    "eye_away", "tab_switch", "window_resize", "screen_overlay", "phone_detected",
    "multiple_persons", "ai_tool_detected", "camera_covered", "camera_off",
    "user_not_in_front", "voice_mismatch", "no_face_detected", "face_mismatch",
}


@app.post("/api/end-session")
def end_session(data: dict):
    sid = data.get("session_id")
    session = sessions.get(sid)
    if session:
        # Only set end_reason="manual" on a still-active session. If it was already
        # ended (e.g. speaker_verification_failed), this endpoint still gets called
        # by the client's cleanup path — don't clobber the real reason with "manual".
        if session.get("phase") != "ended":
            client_reason = data.get("reason")
            if client_reason not in CLIENT_END_REASONS and session.get("start_blocked") == "face_mismatch" \
                    and not any(t.get("question") for t in session.get("conversation", [])):
                # The start face check blocked this interview and it never began.
                _end_interview(session, reason="face_mismatch")
                session["end_message"] = ("The interview could not start: face verification failed — the "
                                          "person on camera did not match the registered photo.")
            else:
                _end_interview(session, reason=client_reason if client_reason in CLIENT_END_REASONS else "manual")
        # Evaluate synchronously, then KEEP the session row. The admin review reads
        # from active_sessions, so deleting here would make every completed interview
        # (and its evaluation) vanish from the review. The submit/stream end paths
        # already keep ended sessions; this stays consistent with them.
        evaluate_interview(session)
        save_candidate_session(session)
        sessions[sid] = session
    return {"ok": True}


@app.get("/api/get-session")
def get_session_endpoint(session_id: str):
    # sessions.get() already falls through Redis to Postgres (see DatabaseSessions).
    session = sessions.get(session_id)
    if not session: raise HTTPException(404, "Session not found")
    return {"session_id": session_id, "phase": session["phase"], "turn": session["turn"],
            "resume": session.get("resume", {}), "mode": session.get("mode", "mock"),
            "has_voice_ref": bool(session.get("user_voice_ref")),
            "has_face_ref": bool(session.get("has_face_ref")),
            "end_reason": session.get("end_reason"),
            "end_message": (END_MESSAGES.get(session.get("end_reason"), "The interview has ended.")
                            if session.get("phase") == "ended" else None)}


@app.post("/api/generate-report")
def generate_report(data: dict):
    """Return the candidate-facing report card.

    Status values the frontend gates on:
      done     — evaluation finished, `scores` populated
      pending  — interview ended but eval still running (frontend should poll)
      skipped  — not enough answered questions to score; `scores` is the stub
                 from evaluate_interview() so the UI can still show a message
      error    — evaluation failed (LLM error, parse error, etc.)
      not_ended — interview is still in progress (shouldn't happen via normal flow)
    """
    sid = data.get("session_id") or ""
    session = sessions.get(sid)
    if not session and database.is_available():
        session = database.get_active_session(sid)
    if not session:
        raise HTTPException(404, "Session not found")

    phase = session.get("phase", "")
    evaluation = session.get("evaluation") or {}
    resume = session.get("resume", {}) or {}

    candidate = {
        "name": resume.get("candidate_name", "Candidate"),
        "domain": str(resume.get("domain", "")).replace("_", " ").title(),
        "level": str(resume.get("level", "")).replace("_", " ").title(),
        "years_experience": resume.get("years_experience", 0),
    }

    if phase != "ended":
        return {"status": "not_ended", "session_id": sid, "phase": phase,
                "turns": session.get("turn", 0), "candidate": candidate}

    status = evaluation.get("status")
    if not status:
        return {"status": "pending", "session_id": sid, "phase": phase,
                "turns": session.get("turn", 0), "candidate": candidate}

    if status == "skipped":
        return {"status": "skipped", "session_id": sid, "phase": phase,
                "turns": session.get("turn", 0), "candidate": candidate,
                "scores": {"status": "skipped",
                           "answered": evaluation.get("answered", 0),
                           "min_questions": _min_answers(session),
                           "reason": evaluation.get("reason", "")}}

    if status == "error":
        return {"status": "error", "session_id": sid, "phase": phase,
                "turns": session.get("turn", 0), "candidate": candidate,
                "error": evaluation.get("error", "Evaluation failed")}

    # status == "done" — strip admin-only fields before returning to candidate.
    pq = evaluation.get("per_question", [])
    if pq:
        pq = _enforce_followup_grouping(session, pq)
    scores = {
        "overall_score": evaluation.get("overall_score"),
        "level_fit": evaluation.get("level_fit"),
        "verdict": evaluation.get("verdict"),
        "communication_score": evaluation.get("communication_score"),
        "communication": evaluation.get("communication"),
        "strengths": evaluation.get("strengths", []),
        "weaknesses": evaluation.get("weaknesses", []),
        "per_question": pq,
        "topic_breakdown": evaluation.get("topic_breakdown", []),
        "summary": evaluation.get("summary", ""),
        "answered": evaluation.get("answered", 0),
        "score_percentage": evaluation.get("score_percentage"),
        "pass_percentage": evaluation.get("pass_percentage"),
        "passed": evaluation.get("passed"),
    }
    return {"status": "done", "session_id": sid, "phase": phase,
            "turns": session.get("turn", 0), "candidate": candidate,
            "scores": scores}


# ── Anti-cheat Config ──────────────────────────────────────────────────

ANTICHEAT_FEATURES = {
    "behavior_guard": {
        "label": "Behavior Guard",
        "description": "Detects personal questions and abusive language from candidates using LLM classification",
        "category": "behavioral",
        "enabled": True,
    },
    "abuse_email_alert": {
        "label": "Abuse Email Alert",
        "description": "Sends email to admin when abusive language is detected and interview is terminated",
        "category": "behavioral",
        "enabled": True,
    },
    "tab_switch": {
        "label": "Tab Switch Detection",
        "description": "Logs when candidate switches browser tabs during the interview",
        "category": "browser",
        "enabled": True,
    },
    "window_blur": {
        "label": "Window Blur Detection",
        "description": "Logs when the interview window loses focus",
        "category": "browser",
        "enabled": True,
    },
    "paste_detect": {
        "label": "Paste Detection",
        "description": "Logs when candidate pastes text into the answer field",
        "category": "browser",
        "enabled": True,
    },
    "screen_share": {
        "label": "Screen Share Detection",
        "description": "Detects if candidate starts screen sharing during the interview",
        "category": "browser",
        "enabled": True,
    },
    "dom_overlay": {
        "label": "AI Extension Detection",
        "description": "Detects high-z-index overlays from AI browser extensions (copilots, assistants)",
        "category": "ai_detect",
        "enabled": True,
    },
    "canary_trigger": {
        "label": "Canary Element Monitor",
        "description": "Hidden DOM element that detects if AI tools read or modify page content",
        "category": "ai_detect",
        "enabled": True,
    },
    "ai_answer_detect": {
        "label": "AI Answer Detection",
        "description": "Checks if candidate answers are AI-generated using Sapling API and LLM analysis",
        "category": "ai_detect",
        "enabled": True,
    },
    "phone_detect": {
        "label": "Mobile Phone Detection",
        "description": "Uses COCO-SSD model to detect mobile phones in webcam feed during interview",
        "category": "camera",
        "enabled": True,
    },
    "face_detect": {
        "label": "Face Detection",
        "description": "Verify candidate face is visible on camera throughout the interview",
        "category": "camera",
        "enabled": False,
    },
"eye_away": {
        "label": "Eye Tracking",
        "description": "Server-side gaze classifier (MediaPipe + RandomForest ensemble) flags when candidate looks off-screen",
        "category": "camera",
        "enabled": True,
    },
    "multiple_persons": {
        "label": "Background Person Detection",
        "description": "Detects if another person is visible in the camera using COCO-SSD body detection",
        "category": "camera",
        "enabled": True,
    },
    "face_comparison": {
        "label": "Face ID Verification (AWS)",
        "description": "Periodically compares candidate face against registered reference using AWS Rekognition CompareFaces every 60 seconds",
        "category": "camera",
        "enabled": True,
    },
}


# ── Gaze classifier ───────────────────────────────────────────────────
# Server-side ensemble (ExtraTrees, trained on eye + iris landmarks from
# MediaPipe FaceLandmarker) classifying gaze as left / right / straight.
# Browser extracts 90 features per frame and POSTs them here for inference.
GAZE_MODEL_PATH   = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "models", "gaze_ensemble_model.pkl")
_GAZE_BUNDLE      = None
_GAZE_DEFAULT_LBL = ["left", "right", "straight"]


def _load_gaze_bundle():
    global _GAZE_BUNDLE
    if _GAZE_BUNDLE is not None:
        return _GAZE_BUNDLE
    try:
        import joblib
        bundle = joblib.load(GAZE_MODEL_PATH)
        _GAZE_BUNDLE = bundle
        labels = bundle.get("label_names") or _GAZE_DEFAULT_LBL
        n_feat = len(bundle.get("feature_columns", []) or [])
        log.info(f"[Gaze] Loaded {os.path.basename(GAZE_MODEL_PATH)} — "
                 f"model={bundle.get('name', '?')}, features={n_feat}, classes={labels}")
        return bundle
    except Exception as e:
        log.error(f"[Gaze] Failed to load model from {GAZE_MODEL_PATH}: {e}")
        return None


@app.post("/api/get-comparison")
def get_comparison_public(data: dict):
    """
    Public endpoint for candidates to view their progress comparison.
    Returns comparison between current and previous interview(s).
    """
    sid = data.get("session_id", "")
    session = sessions.get(sid)
    if not session and database.is_available():
        session = database.get_active_session(sid)
    if not session:
        raise HTTPException(404, "Session not found")

    # Check if evaluation has comparison already stored
    evaluation = session.get("evaluation", {})
    if evaluation and "comparison" in evaluation:
        return evaluation["comparison"]

    # Generate comparison on-the-fly if not stored
    email = session.get("resume", {}).get("email")
    if not email:
        return {
            "status": "no_email",
            "message": "Session does not have candidate email"
        }

    previous_sessions = get_candidate_previous(email, session.get("mode", "mock"))
    previous_sessions = [s for s in previous_sessions if s.get("session_id") != sid]

    if not previous_sessions:
        return {
            "status": "no_history",
            "message": "This is your first interview. Keep going!"
        }

    try:
        comparison = comparison_analysis.compare_interviews(
            current_session=session,
            previous_sessions=previous_sessions,
            openai_client=openai_client,
            model=RUNTIME_CONFIG.get("eval_model", "gpt-4o-mini")
        )
        return comparison
    except Exception as e:
        log.error(f"[Comparison] Failed to generate public comparison: {e}")
        return {
            "status": "error",
            "message": f"Failed to generate comparison: {str(e)}"
        }


@app.post("/api/anticheat-event")
def anticheat_event(data: dict):
    event_type = data.get("event_type", "")
    # Check if this event type's feature is enabled
    feature_map = {
        "tab_switch": "tab_switch", "window_blur": "window_blur",
        "paste_event": "paste_detect", "screen_share": "screen_share",
        "dom_overlay": "dom_overlay", "canary_triggered": "canary_trigger",
        "eye_away": "eye_away",
    }
    feature_key = feature_map.get(event_type)
    if feature_key and not ANTICHEAT_FEATURES.get(feature_key, {}).get("enabled", True):
        return {"ok": True, "ignored": True}
    # Log the event
    sid = data.get("session_id", "")
    session = sessions.get(sid)
    face = None
    if session and event_type == "face_check":
        meta = data.get("metadata")
        image_b64 = meta.get("face_image", "") if isinstance(meta, dict) else ""
        if "," in image_b64[:100]:          # tolerate a data: URL prefix
            image_b64 = image_b64.split(",", 1)[1]
        face = _check_face_snapshot(sid, session, image_b64)
        if face:
            session = sessions.get(sid) or session   # re-read: the compare took a moment
    if session:
        session.setdefault("anticheat_log", []).append({
            "event_type": event_type,
            "turn": data.get("turn", 0),
            "timestamp": data.get("timestamp", time.time()),
            "metadata": data.get("metadata", ""),
        })
        if face:
            _record_face_result(session, face.pop("_r"))
            if face["should_end"] and session.get("phase") != "ended":
                _end_interview(session, reason=face["end_reason"])
        sessions[sid] = session
    if face:
        return {"ok": True, "face": face, "should_end": face["should_end"],
                "end_reason": face["end_reason"], "end_message": face["end_message"]}
    return {"ok": True}

@app.get("/api/anticheat-settings")
async def anticheat_settings():
    return {k: v["enabled"] for k, v in ANTICHEAT_FEATURES.items()}


@app.post("/api/anticheat/gaze")
def anticheat_gaze(data: dict):
    """Pure gaze inference. Browser extracts the 90-float feature vector from
    MediaPipe FaceLandmarker and POSTs it here once per second. Returns the
    predicted direction plus per-class probabilities. The browser owns the
    consecutive-frames debounce; this endpoint stays stateless."""
    if not ANTICHEAT_FEATURES.get("eye_away", {}).get("enabled", False):
        return {"ok": True, "ignored": True, "reason": "feature_disabled"}
    bundle = _load_gaze_bundle()
    if not bundle:
        raise HTTPException(503, "Gaze model unavailable")
    feats = data.get("features")
    expected = len(bundle.get("feature_columns", []) or []) or 90
    if not isinstance(feats, list) or len(feats) != expected:
        raise HTTPException(400, f"Expected 'features' as a list of {expected} floats")
    try:
        import numpy as np
        x = np.asarray(feats, dtype=np.float32).reshape(1, -1)
        if not np.all(np.isfinite(x)):
            raise HTTPException(400, "Features contain NaN or inf")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "Could not parse features as floats")

    model  = bundle["model"]
    labels = bundle.get("label_names") or _GAZE_DEFAULT_LBL
    t0 = time.time()
    pred_idx = int(model.predict(x)[0])
    proba = None
    if hasattr(model, "predict_proba"):
        proba = model.predict_proba(x)[0].tolist()
    latency_ms = round((time.time() - t0) * 1000)

    out = {"ok": True, "gaze": labels[pred_idx], "latency_ms": latency_ms}
    if proba is not None:
        out["confidence"] = float(max(proba))
        out["proba"] = {labels[i]: float(p) for i, p in enumerate(proba)}
    return out

@app.post("/api/sim/ai-done")
async def sim_ai_done(data: dict):
    return {"ok": True}


# ── LMS Integration API ────────────────────────────────────────────────────

@app.get("/api/lms/quota")
def get_lms_quota(request: Request, email: str = None, interview_type: str = "technical"):
    """GET user's interview quota (interview count). interview_type: technical (default) or hr."""
    api_key = request.headers.get("X-API-Key", "")
    if not LMS_API_KEY or api_key != LMS_API_KEY:
        raise HTTPException(401, "Invalid or missing API key.")
    if not email:
        raise HTTPException(400, "email parameter is required")
    mode = _parse_interview_type(interview_type)
    if not mode:
        raise HTTPException(400, "interview_type must be 'technical' or 'hr'")
    interview_count, interview_limit = _interview_usage(email, mode)
    return {
        "ok": True,
        "email": email,
        "interview_count": interview_count,
        "max_interviews": interview_limit,
        "interviews_remaining": max(0, interview_limit - interview_count),
    }


@app.get("/api/lms/interview-results")
def get_lms_interview_results(
    request: Request,
    email: str = None,
    session_id: str = None,
    domain: str = None,
    batch_name: str = None,
    limit: int = 100,
    offset: int = 0
):
    api_key = request.headers.get("X-API-Key", "")
    if not LMS_API_KEY or api_key != LMS_API_KEY:
        raise HTTPException(401, "Invalid or missing API key.")
    """
    GET endpoint for lms_interview_results view.

    Query parameters:
    - email: Filter by candidate email
    - session_id: Get specific session
    - domain: Filter by domain (Physical Design, Design Verification, Analog Layout)
    - batch_name: Filter by batch name (group-wise results)
    - limit: Max results (default 100, max 1000)
    - offset: Pagination offset

    Returns JSON array of interview results with evaluation, anti-cheat, and conversation data.
    """
    # Validate limit
    if limit < 1 or limit > 1000:
        raise HTTPException(400, "limit must be between 1 and 1000")

    # Build query
    query = "SELECT * FROM lms_interview_results WHERE 1=1"
    params = []

    if session_id:
        query += " AND session_id = %s"
        params.append(session_id)

    if email:
        query += " AND email = %s"
        params.append(email)

    if domain:
        query += " AND domain = %s"
        params.append(domain)

    if batch_name:
        query += " AND batch_name = %s"
        params.append(batch_name)

    # Order by most recent first
    query += " ORDER BY completed_at DESC"

    # Pagination
    query += " LIMIT %s OFFSET %s"
    params.extend([limit, offset])

    try:
        log.info(f"[LMS] Query: {query}")
        log.info(f"[LMS] Params: {params}")
        with database.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(query, tuple(params))
                rows = cur.fetchall()
                columns = [desc[0] for desc in cur.description]

        # Convert to JSON-serializable format
        results = []
        for row in rows:
            result = dict(zip(columns, row))
            # Convert datetime to ISO string
            if result.get("started_at"):
                result["started_at"] = result["started_at"].isoformat()
            if result.get("completed_at"):
                result["completed_at"] = result["completed_at"].isoformat()
            results.append(result)

        return {
            "ok": True,
            "count": len(results),
            "limit": limit,
            "offset": offset,
            "results": results
        }

    except Exception as e:
        log.error(f"Error fetching LMS interview results: {e}")
        log.error(f"[DB] Error: {e}")
        raise HTTPException(500, "Database error")


@app.get("/api/lms/batch-summary")
def get_lms_batch_summary(batch_name: str = None):
    """
    GET batch-wise interview summary with candidate details.

    Query parameters:
    - batch_name: Filter for a specific batch (omit to get all batches)

    Returns per-batch counts, average scores, and list of candidates.
    """
    try:
        with database.get_conn() as conn:
            with conn.cursor() as cur:
                summary_query = """
                    SELECT
                        batch_name,
                        COUNT(*)                              AS total_interviews,
                        COUNT(*) FILTER (WHERE eval_status = 'completed') AS completed,
                        ROUND(AVG(overall_score)::numeric, 2) AS avg_score,
                        ROUND(AVG(communication_score)::numeric, 2) AS avg_communication
                    FROM lms_interview_results
                    WHERE batch_name != '' AND COALESCE(mode, '') <> 'hr'
                """
                params = []
                if batch_name:
                    summary_query += " AND batch_name = %s"
                    params.append(batch_name)
                summary_query += " GROUP BY batch_name ORDER BY batch_name"
                cur.execute(summary_query, tuple(params))
                summary_rows = cur.fetchall()
                summary_cols = [desc[0] for desc in cur.description]

                candidates_query = """
                    SELECT batch_name, session_id, email, candidate_name, domain,
                           overall_score, communication_score, grade, eval_status,
                           verdict, started_at, completed_at
                    FROM lms_interview_results
                    WHERE batch_name != '' AND COALESCE(mode, '') <> 'hr'
                """
                params2 = []
                if batch_name:
                    candidates_query += " AND batch_name = %s"
                    params2.append(batch_name)
                candidates_query += " ORDER BY batch_name, completed_at DESC"
                cur.execute(candidates_query, tuple(params2))
                cand_rows = cur.fetchall()
                cand_cols = [desc[0] for desc in cur.description]

        candidates_by_batch = {}
        for row in cand_rows:
            c = dict(zip(cand_cols, row))
            if c.get("started_at"):
                c["started_at"] = c["started_at"].isoformat()
            if c.get("completed_at"):
                c["completed_at"] = c["completed_at"].isoformat()
            bn = c.pop("batch_name")
            candidates_by_batch.setdefault(bn, []).append(c)

        batches = []
        for row in summary_rows:
            b = dict(zip(summary_cols, row))
            if b.get("avg_score") is not None:
                b["avg_score"] = float(b["avg_score"])
            if b.get("avg_communication") is not None:
                b["avg_communication"] = float(b["avg_communication"])
            b["candidates"] = candidates_by_batch.get(b["batch_name"], [])
            batches.append(b)

        return {"ok": True, "batches": batches}

    except Exception as e:
        log.error(f"Error fetching batch summary: {e}")
        log.error(f"[DB] Error: {e}")
        raise HTTPException(500, "Database error")


# ── Face Comparison (AWS Rekognition) ─────────────────────────────────────
FACE_COMPARE_THRESHOLD = 90.0   # minimum similarity % for CompareFaces

@app.get("/api/face/check")
def face_check(email: str = ""):
    """Check if a candidate already has a stored face reference (by email)."""
    if not email:
        return {"ok": True, "has_reference": False}
    face_bytes, confidence, wearing_glasses = database.get_face_reference(email)
    return {
        "ok": True,
        "has_reference": face_bytes is not None,
        "wearing_glasses": wearing_glasses,
    }


@app.post("/api/face/register")
def face_register(data: dict):
    """Register a reference face image (base64 JPEG) from webcam capture.
    Validates with DetectFaces, detects glasses, persists in DB by email."""
    image_b64 = data.get("image", "")
    email = data.get("email", "")
    if not image_b64:
        raise HTTPException(400, "Missing image")
    if not rekognition_client:
        return {"ok": False, "error": "AWS Rekognition not configured — cannot register face"}
    wearing_glasses = False
    try:
        img_bytes = base64.b64decode(image_b64)
        _fr_t0 = time.time()
        resp = rekognition_client.detect_faces(
            Image={"Bytes": img_bytes},
            Attributes=["ALL"]
        )
        _fr_ms = round((time.time() - _fr_t0) * 1000)
        threading.Thread(target=database.log_llm_call, args=(
            "", "Rekognition_face_register", "aws-rekognition-detect-faces",
            0, 0, _fr_ms, _REKOGNITION_COST_PER_IMAGE), daemon=True).start()
        faces = resp.get("FaceDetails", [])
        if len(faces) == 0:
            return {"ok": False, "error": "No face detected in the image"}
        if len(faces) > 1:
            return {"ok": False, "error": "Multiple faces detected — only one person should be visible"}
        face = faces[0]
        quality = face.get("Quality", {})
        brightness = quality.get("Brightness", 100)
        sharpness = quality.get("Sharpness", 100)
        face_conf = face.get("Confidence", 100)
        log.info(f"[FaceRegister] Quality — brightness={brightness:.0f} sharpness={sharpness:.0f} conf={face_conf:.0f}")
        if brightness < 30:
            return {"ok": False, "error": "Your face is too dark. Add more light in front of you (avoid sitting with a window or lamp behind you), then capture again."}
        if brightness > 92:
            return {"ok": False, "error": "The image is overexposed by bright light. Move away from the strong light source or dim it, then capture again."}
        if sharpness < 15:
            return {"ok": False, "error": "Your face isn't clear — the image is blurry. Hold still, improve the lighting, and make sure the camera lens is clean, then capture again."}
        if face_conf < 90:
            return {"ok": False, "error": "Your face isn't clearly visible. Face the camera directly in good, even lighting, then capture again."}
        glasses_info = face.get("Eyeglasses", {})
        wearing_glasses = glasses_info.get("Value", False) and glasses_info.get("Confidence", 0) > 80
        log.info(f"[FaceRegister] Glasses detected: {wearing_glasses} (confidence={glasses_info.get('Confidence', 0):.1f}%)")
    except Exception as e:
        log.error(f"[FaceRegister] DetectFaces failed: {e}")
        raise HTTPException(500, "Face detection failed")
    # Persist in DB by email (reusable across sessions)
    if email:
        img_bytes = base64.b64decode(image_b64)
        if not database.save_face_reference(email, img_bytes, 0, wearing_glasses=wearing_glasses):
            log.error(f"[FaceRegister] WARNING: failed to save face reference for {email}")
            raise HTTPException(500, "Failed to save face reference")
        log.info(f"[FaceRegister] Reference face persisted for {email} ({len(img_bytes)} bytes, glasses={wearing_glasses})")
    return {"ok": True, "face_registered": True, "wearing_glasses": wearing_glasses}


@app.post("/api/face/detect-glasses")
def face_detect_glasses(data: dict):
    """Detect if the person in the image is wearing glasses. Used for pre-interview check."""
    if not rekognition_client:
        return {"ok": False, "error": "AWS Rekognition not configured"}
    image_b64 = data.get("image", "")
    if not image_b64:
        raise HTTPException(400, "Missing image")
    try:
        img_bytes = base64.b64decode(image_b64)
        _dg_t0 = time.time()
        resp = rekognition_client.detect_faces(
            Image={"Bytes": img_bytes},
            Attributes=["ALL"]
        )
        _dg_ms = round((time.time() - _dg_t0) * 1000)
        threading.Thread(target=database.log_llm_call, args=(
            "", "Rekognition_detect_glasses", "aws-rekognition-detect-faces",
            0, 0, _dg_ms, _REKOGNITION_COST_PER_IMAGE), daemon=True).start()
        faces = resp.get("FaceDetails", [])
        if not faces:
            return {"ok": True, "wearing_glasses": False, "no_face": True}
        glasses_info = faces[0].get("Eyeglasses", {})
        wearing = glasses_info.get("Value", False) and glasses_info.get("Confidence", 0) > 80
        return {"ok": True, "wearing_glasses": wearing, "confidence": round(glasses_info.get("Confidence", 0), 1)}
    except Exception as e:
        log.error(f"[FaceDetectGlasses] Error: {e}")
        return {"ok": False, "error": str(e)}


@app.post("/api/face/compare")
def face_compare(data: dict):
    """Compare a webcam frame against the registered reference face."""
    if not ANTICHEAT_FEATURES.get("face_comparison", {}).get("enabled", True):
        return {"ok": True, "ignored": True, "reason": "feature_disabled"}
    if not rekognition_client:
        raise HTTPException(503, "AWS Rekognition not configured")
    sid = data.get("session_id", "")
    image_b64 = data.get("image", "")
    if not sid or not image_b64:
        raise HTTPException(400, "Missing session_id or image")
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, "Session not found")
    try:
        r = _compare_face_image(session, image_b64)
    except Exception as e:
        log.error(f"[FaceCompare] Error: {e}")
        raise HTTPException(500, "Face comparison failed")
    if r.get("skipped"):
        return {"ok": True, "skipped": True, "reason": r["reason"]}
    _record_face_result(session, r)
    sessions[sid] = session
    if r.get("error"):
        return {"ok": True, "matched": False, "similarity": 0, "error": r["error"]}
    return {"ok": True, "matched": r["matched"], "similarity": r["similarity"],
            "threshold": FACE_COMPARE_THRESHOLD, "faces_in_target": r["faces_in_target"]}


def _compare_face_image(session, image_b64):
    """Compare one webcam frame with the student's registered face (AWS Rekognition).
    Returns {"skipped": True, "reason"} when there is nothing to compare against, else
    {matched, similarity, faces_in_target, error?, ms}. Does not modify the session."""
    if not session.get("has_face_ref", False):
        return {"skipped": True, "reason": "no_reference_face"}
    candidate_email = session.get("resume", {}).get("email", "")
    if not candidate_email:
        return {"skipped": True, "reason": "no_email_in_session"}
    ref_bytes, _, _ = database.get_face_reference(candidate_email)
    if not ref_bytes:
        return {"skipped": True, "reason": "face_not_found_in_db"}
    t0 = time.time()
    try:
        resp = rekognition_client.compare_faces(
            SourceImage={"Bytes": ref_bytes},
            TargetImage={"Bytes": base64.b64decode(image_b64)},
            SimilarityThreshold=0.0,
        )
    except rekognition_client.exceptions.InvalidParameterException:
        # No face in the frame
        return {"matched": False, "similarity": 0.0, "faces_in_target": 0,
                "error": "no_face_detected", "ms": round((time.time() - t0) * 1000)}
    matches = resp.get("FaceMatches", [])
    similarity = matches[0]["Similarity"] if matches else 0.0
    return {"matched": bool(matches) and similarity >= FACE_COMPARE_THRESHOLD,
            "similarity": round(similarity, 2), "faces_in_target": len(matches),
            "ms": round((time.time() - t0) * 1000)}


def _record_face_result(session, r):
    """Add a comparison's cost to obs_log and, when it failed, a face_comparison event."""
    if not r.get("error"):
        session.setdefault("obs_log", []).append(
            _obs_entry("Rekognition", "aws-rekognition-compare-faces", r.get("ms", 0),
                       cost_usd=_REKOGNITION_COST_PER_IMAGE))
    if not r["matched"]:
        meta = (f"error={r['error']}" if r.get("error")
                else f"similarity={r['similarity']:.1f}%, matched=False")
        session.setdefault("anticheat_log", []).append({
            "event_type": "face_comparison", "turn": session.get("turn", 0),
            "timestamp": time.time(), "metadata": meta})
        log.warning(f"[FaceCompare] Session {session.get('id', '?')[:8]}: ALERT — {meta}")


# LMS interview page: it posts a face_check snapshot (~every 30 s) to /api/anticheat-event.
# Compare one per FACE_SNAPSHOT_INTERVAL_SEC; after a failed one, compare the next snapshots
# straight away, and end the interview after FACE_SNAPSHOT_MISMATCH_LIMIT failures in a row
# (same as voice_agent_ui.html: first failure + 2 re-checks).
FACE_SNAPSHOT_INTERVAL_SEC = 60
FACE_SNAPSHOT_MISMATCH_LIMIT = 3
_face_state: dict = {}   # session_id -> {"last": ts, "count": consecutive failures}
_face_lock = threading.Lock()


def _check_face_snapshot(sid, session, image_b64):
    """Returns None when this snapshot isn't compared, else the result for the LMS."""
    if session.get("phase") == "ended" or not image_b64 or not rekognition_client:
        return None
    if not ANTICHEAT_FEATURES.get("face_comparison", {}).get("enabled", True):
        return None
    now = time.time()
    with _face_lock:
        st = _face_state.setdefault(sid, {"last": 0.0, "count": 0})
        if st["count"] == 0 and now - st["last"] < FACE_SNAPSHOT_INTERVAL_SEC:
            return None
        st["last"] = now
    try:
        r = _compare_face_image(session, image_b64)
    except Exception as e:
        log.error(f"[FaceSnapshot] {sid[:8]} — compare failed: {e}")
        return None
    if r.get("skipped"):
        return None
    with _face_lock:
        st["count"] = 0 if r["matched"] else st["count"] + 1
        count = st["count"]
    reason = r.get("error") or "face_mismatch"
    end = count >= FACE_SNAPSHOT_MISMATCH_LIMIT
    log.info(f"[FaceSnapshot] {sid[:8]} — similarity={r['similarity']}% matched={r['matched']} "
             f"consecutive_failures={count}{' - INTERVIEW TERMINATED' if end else ''}")
    out = {"matched": r["matched"], "similarity": r["similarity"],
           "consecutive_failures": count, "error": r.get("error"),
           "should_end": end, "end_reason": reason if end else None,
           "end_message": END_MESSAGES[reason] if end else None, "_r": r}
    return out


# ── Admin: LLM Config ───────────────────────────────────────────────────

AVAILABLE_MODELS = [
    # Fast tier
    {"id": "gpt-4o-mini", "name": "GPT-4o Mini", "tier": "fast", "input_cost": "$0.15/1M", "output_cost": "$0.60/1M", "latency": "~1-2s", "context": "128K", "best_for": "Fast, cheap"},
    {"id": "gpt-4.1-mini", "name": "GPT-4.1 Mini", "tier": "fast", "input_cost": "$0.40/1M", "output_cost": "$1.60/1M", "latency": "~1-2s", "context": "1M", "best_for": "Smarter than 4o-mini, 1M context"},
    {"id": "us.anthropic.claude-haiku-4-5-20251001-v1:0", "name": "Claude Haiku 4.5", "tier": "fast", "input_cost": "$1.00/1M", "output_cost": "$5.00/1M", "latency": "~0.5-1s", "context": "200K", "best_for": "Question generation"},
    {"id": "grok-4-1-fast-non-reasoning", "name": "Grok 4.1 Fast", "tier": "fast", "input_cost": "$0.20/1M", "output_cost": "$0.50/1M", "latency": "~0.3-0.5s", "context": "2M", "best_for": "Fastest response"},
    {"id": "us.meta.llama4-maverick-17b-instruct-v1:0", "name": "Llama 4 Maverick 17B", "tier": "fast", "input_cost": "$0.17/1M", "output_cost": "$0.17/1M", "latency": "~0.5-1s", "context": "128K", "best_for": "Cheapest"},
    {"id": "us.meta.llama4-scout-17b-instruct-v1:0", "name": "Llama 4 Scout 17B", "tier": "fast", "input_cost": "$0.17/1M", "output_cost": "$0.17/1M", "latency": "~0.5-1s", "context": "128K", "best_for": "Fast, cheap"},
    {"id": "us.amazon.nova-lite-v1:0", "name": "Amazon Nova Lite", "tier": "fast", "input_cost": "$0.06/1M", "output_cost": "$0.24/1M", "latency": "~0.5s", "context": "300K", "best_for": "AWS native, cheapest"},
    {"id": "us.amazon.nova-micro-v1:0", "name": "Amazon Nova Micro", "tier": "fast", "input_cost": "$0.035/1M", "output_cost": "$0.14/1M", "latency": "~0.3s", "context": "128K", "best_for": "Ultra-cheap"},
    # Balanced tier
    {"id": "us.anthropic.claude-sonnet-4-6", "name": "Claude Sonnet 4.6", "tier": "balanced", "input_cost": "$3.00/1M", "output_cost": "$15.00/1M", "latency": "~1-2s", "context": "200K", "best_for": "Evaluation, best balance"},
    {"id": "us.anthropic.claude-sonnet-4-5-20250929-v1:0", "name": "Claude Sonnet 4.5", "tier": "balanced", "input_cost": "$3.00/1M", "output_cost": "$15.00/1M", "latency": "~1-2s", "context": "200K", "best_for": "Evaluation"},
    {"id": "grok-4-1-fast-reasoning", "name": "Grok 4.1 Fast Reasoning", "tier": "balanced", "input_cost": "$0.20/1M", "output_cost": "$0.50/1M", "latency": "~1-2s", "context": "2M", "best_for": "Reasoning tasks"},
    {"id": "us.amazon.nova-pro-v1:0", "name": "Amazon Nova Pro", "tier": "balanced", "input_cost": "$0.80/1M", "output_cost": "$3.20/1M", "latency": "~1-2s", "context": "300K", "best_for": "AWS balanced"},
    {"id": "us.meta.llama3-3-70b-instruct-v1:0", "name": "Llama 3.3 70B", "tier": "balanced", "input_cost": "$0.72/1M", "output_cost": "$0.72/1M", "latency": "~1-2s", "context": "128K", "best_for": "Open source, strong"},
    {"id": "us.deepseek.r1-v1:0", "name": "DeepSeek R1", "tier": "balanced", "input_cost": "$1.35/1M", "output_cost": "$5.40/1M", "latency": "~2-4s", "context": "128K", "best_for": "Deep reasoning"},
    {"id": "us.mistral.pixtral-large-2502-v1:0", "name": "Mistral Pixtral Large", "tier": "balanced", "input_cost": "$2.00/1M", "output_cost": "$6.00/1M", "latency": "~1-2s", "context": "128K", "best_for": "Multimodal"},
    # Premium tier
    {"id": "us.anthropic.claude-opus-4-6-v1", "name": "Claude Opus 4.6", "tier": "premium", "input_cost": "$15.00/1M", "output_cost": "$75.00/1M", "latency": "~3-5s", "context": "200K", "best_for": "Highest accuracy"},
    {"id": "us.anthropic.claude-opus-4-5-20251101-v1:0", "name": "Claude Opus 4.5", "tier": "premium", "input_cost": "$15.00/1M", "output_cost": "$75.00/1M", "latency": "~3-5s", "context": "200K", "best_for": "Premium evaluation"},
    {"id": "us.amazon.nova-premier-v1:0", "name": "Amazon Nova Premier", "tier": "premium", "input_cost": "$2.50/1M", "output_cost": "$10.00/1M", "latency": "~2-4s", "context": "300K", "best_for": "AWS premium"},
    {"id": "us.writer.palmyra-x5-v1:0", "name": "Writer Palmyra X5", "tier": "premium", "input_cost": "$5.00/1M", "output_cost": "$25.00/1M", "latency": "~2-3s", "context": "128K", "best_for": "Enterprise writing"},
]

@app.get("/api/admin/llm-config")
async def get_llm_config(_=Depends(require_admin)):
    _sync_runtime_config()
    return {"qgen_model": RUNTIME_CONFIG["qgen_model"], "eval_model": RUNTIME_CONFIG["eval_model"], "available_models": AVAILABLE_MODELS}

@app.post("/api/admin/llm-config")
async def set_llm_config(data: dict, _=Depends(require_admin)):
    if "qgen_model" in data: RUNTIME_CONFIG["qgen_model"] = data["qgen_model"]
    if "eval_model" in data: RUNTIME_CONFIG["eval_model"] = data["eval_model"]
    _persist_runtime_config()
    return {"status": "success", "qgen_model": RUNTIME_CONFIG["qgen_model"], "eval_model": RUNTIME_CONFIG["eval_model"]}

@app.get("/api/admin/llm-prompts")
async def get_llm_prompts(level: str = "", _=Depends(require_admin)):
    """Return the editable evaluation prompts. The admin UI shows one level at a
    time; `eval_prompt` is that level's prompt (back-compat for the single textarea)."""
    lvl = "experienced_junior" if level in ("", "fresh_graduate", "trained_fresher") else level
    if lvl not in EVAL_PROMPTS:
        lvl = "experienced_junior"
    return {
        "level": lvl,
        "levels": list(EVAL_PROMPTS.keys()),
        "eval_prompt": EVAL_PROMPTS[lvl],
        "eval_prompts": EVAL_PROMPTS,
    }

@app.post("/api/admin/llm-prompts")
async def set_llm_prompts(data: dict, _=Depends(require_admin)):
    if data.get("reset_eval"):
        EVAL_PROMPTS.update(_DEFAULT_EVAL_PROMPTS)
        return {"status": "success", "reset": True}
    if "eval_prompt" in data:
        lvl = data.get("level", "experienced_junior")
        if lvl in ("fresh_graduate", "trained_fresher"):
            lvl = "experienced_junior"
        if lvl in EVAL_PROMPTS:
            EVAL_PROMPTS[lvl] = data["eval_prompt"]
    return {"status": "success"}

@app.get("/api/admin/qgen-prompt")
async def get_qgen_prompt(domain: str = "physical_design", level: str = "experienced_junior", name: str = "Sample", _=Depends(require_admin)):
    prompt = get_interview_prompt(level, domain)
    prompt += f"\nCANDIDATE: {name} | {level.replace('_',' ')} | Tools: not specified"
    return {"prompt": prompt}


@app.get("/api/admin/interview-prompt")
async def get_interview_prompt_admin(domain: str = "physical_design", level: str = "experienced_junior", _=Depends(require_admin)):
    """Return the raw interviewer prompt file for the given domain + level.
    Used by the LLM Config viewer in the admin UI."""
    valid_levels = {"trained_fresher", "experienced_junior", "experienced_senior", "fresh_graduate"}
    if domain not in SUPPORTED_DOMAINS or level not in valid_levels:
        raise HTTPException(400, f"Invalid domain or level. Allowed domains: {list(SUPPORTED_DOMAINS.keys())}, levels: {valid_levels}")
    # fresh_graduate and trained_fresher both route to experienced_junior prompts now.
    effective_level = "experienced_junior" if level in ("fresh_graduate", "trained_fresher") else level
    filename = f"{effective_level}_{domain}.md"
    prompt = get_interview_prompt(level, domain)
    return {"prompt": prompt, "filename": filename, "level": level, "domain": domain}


# ── Admin: Verification Telemetry ────────────────────────────────────────

def _verification_summary(sid, d):
    """Reduce one session blob to just its identity-verification state.

    Deliberately narrow. It reports whether each reference exists and how the
    checks scored — never the references themselves and never interview content.
    Excluded on purpose: the raw voice sample (user_voice_ref), the reference
    embedding, résumé text, and the conversation. Those are what make this table
    sensitive, and none of them are needed to answer "did the check run, and what
    did it score"."""
    resume = d.get("resume") or {}
    anticheat = d.get("anticheat_log") or []
    face_events = [
        {"event": e.get("event_type"), "turn": e.get("turn"), "detail": e.get("metadata")}
        for e in anticheat
        if "face" in str(e.get("event_type", ""))
    ]
    started = d.get("started_at")
    return {
        "session_id": sid,
        "candidate": resume.get("candidate_name"),
        "email": resume.get("email"),
        "domain": resume.get("domain"),
        "started_at": datetime.fromtimestamp(started, tz=timezone.utc).isoformat() if started else None,
        "turns": d.get("turn", 0),
        "phase": d.get("phase"),
        "end_reason": d.get("end_reason"),
        "lms_source": bool(d.get("lms_source")),
        "face": {
            "reference_registered": bool(d.get("has_face_ref")),
            "reference_glasses": d.get("face_ref_glasses"),
            "events": face_events,
        },
        "voice": {
            # Present before turn 1; consumed into the embedding on first check.
            "sample_pending": bool(d.get("user_voice_ref")),
            "reference_enrolled": bool(d.get("speaker_ref_embedding")),
            "mismatch_flag": bool(d.get("speaker_mismatch")),
            "mismatch_count": d.get("speaker_mismatch_count", 0),
            "mismatches": [
                {"turn": m.get("turn"), "score": m.get("score"), "vs": m.get("vs")}
                for m in (d.get("speaker_mismatches") or [])
            ],
        },
    }


@app.get("/api/admin/verification-telemetry")
async def verification_telemetry(limit: int = 10, session_id: str = "", _=Depends(require_admin)):
    """Read-only view of face/voice verification state for recent sessions.

    Exists so identity-check behaviour can be inspected without shell access to the
    host. Admin-authenticated and strictly read-only; it runs one fixed query and
    accepts no caller-supplied SQL."""
    if not database.is_available():
        raise HTTPException(503, "Database not available")
    limit = max(1, min(limit, 50))
    import json as _json
    with database.get_conn() as conn:
        with conn.cursor() as cur:
            if session_id:
                cur.execute("SELECT session_id, session_data FROM active_sessions "
                            "WHERE session_id = %s", (session_id,))
            else:
                cur.execute("SELECT session_id, session_data FROM active_sessions "
                            "ORDER BY (session_data->>'started_at')::float DESC NULLS LAST "
                            "LIMIT %s", (limit,))
            rows = cur.fetchall()
    out = []
    for sid, d in rows:
        if isinstance(d, str):
            d = _json.loads(d)
        out.append(_verification_summary(sid, d))
    return {"count": len(out),
            "thresholds": {"face_similarity_pct": FACE_COMPARE_THRESHOLD,
                           "speaker_cosine": SPEAKER_VERIFY_THRESHOLD,
                           "speaker_min_audio_sec": SPEAKER_MIN_AUDIO_SEC},
            "sessions": out}


# ── Admin: Voice Config ──────────────────────────────────────────────────

@app.post("/api/toggle-tts")
async def toggle_tts(data: dict, _=Depends(require_admin)):
    RUNTIME_CONFIG["tts_enabled"] = data.get("enabled", True)
    _persist_runtime_config()
    return {"ok": True, "tts_enabled": RUNTIME_CONFIG["tts_enabled"]}

@app.get("/api/tts-status")
async def tts_status():
    _sync_runtime_config()
    return {"tts_enabled": RUNTIME_CONFIG["tts_enabled"]}

@app.get("/api/admin/stt-config")
async def get_stt_config(_=Depends(require_admin)):
    _sync_runtime_config()
    return {
        "provider": RUNTIME_CONFIG["stt_provider"],
        "model": RUNTIME_CONFIG["stt_model"],
        "available": [
            {"provider": "openai", "model": "gpt-4o-mini-transcribe", "name": "OpenAI Whisper (gpt-4o-mini-transcribe)", "latency": "~500-1300ms", "cost": "$0.006/min"},
            {"provider": "openai", "model": "whisper-1", "name": "OpenAI Whisper-1", "latency": "~400-800ms", "cost": "$0.006/min"},
            {"provider": "deepgram", "model": "nova-3", "name": "Deepgram Nova-3 (fastest)", "latency": "~200-500ms", "cost": "$0.0059/min"},
            {"provider": "deepgram", "model": "nova-2", "name": "Deepgram Nova-2", "latency": "~300-600ms", "cost": "$0.0043/min"},
            {"provider": "inworld", "model": "inworld/inworld-stt-1", "name": "Inworld STT-1", "latency": "~300-800ms", "cost": "$0.15/hr ($0.0025/min)"},
        ],
    }

@app.post("/api/admin/stt-config")
async def set_stt_config(data: dict, _=Depends(require_admin)):
    if "provider" in data:
        RUNTIME_CONFIG["stt_provider"] = data["provider"]
    if "model" in data:
        RUNTIME_CONFIG["stt_model"] = data["model"]
    _persist_runtime_config()
    log.info(f"[STT Config] Changed to {RUNTIME_CONFIG['stt_provider']}/{RUNTIME_CONFIG['stt_model']}")
    return {"status": "success", "provider": RUNTIME_CONFIG["stt_provider"], "model": RUNTIME_CONFIG["stt_model"]}

@app.post("/api/admin/stt-test")
async def stt_test(audio: UploadFile = File(...), provider: str = Form("openai"), model: str = Form("gpt-4o-mini-transcribe"), _=Depends(require_admin)):
    """STT Playground — transcribe audio with a specific provider/model for testing."""
    audio_bytes = await audio.read()
    ext = audio.filename.rsplit(".", 1)[-1] if audio.filename else "webm"
    audio_duration_ms = _get_audio_duration_ms(audio_bytes, ext)

    # Temporarily override the provider/model
    orig_provider = RUNTIME_CONFIG.get("stt_provider")
    orig_model = RUNTIME_CONFIG.get("stt_model")
    RUNTIME_CONFIG["stt_provider"] = provider
    RUNTIME_CONFIG["stt_model"] = model
    try:
        transcript, latency_ms, stt_usage = transcribe_audio(audio_bytes, ext)
    finally:
        RUNTIME_CONFIG["stt_provider"] = orig_provider
        RUNTIME_CONFIG["stt_model"] = orig_model

    if stt_usage.get("cost_usd"):
        cost = stt_usage["cost_usd"]
    else:
        cost = _calc_stt_cost(model, audio_duration_ms if audio_duration_ms > 0 else latency_ms)
    return {
        "transcript": transcript,
        "latency_ms": latency_ms,
        "audio_duration_ms": audio_duration_ms,
        "cost_usd": round(cost, 6),
        "provider": provider,
        "model": model,
        "chars": len(transcript),
    }


@app.get("/api/admin/voice-verification")
async def get_voice_verification_config(_=Depends(require_admin)):
    _sync_runtime_config()
    return {
        "enabled": RUNTIME_CONFIG.get("voice_verification_enabled", True),
        "engine": "resemblyzer",
        "threshold": SPEAKER_VERIFY_THRESHOLD,
        "min_audio_sec": SPEAKER_MIN_AUDIO_SEC,
    }

@app.post("/api/admin/voice-verification")
async def set_voice_verification_config(data: dict, _=Depends(require_admin)):
    RUNTIME_CONFIG["voice_verification_enabled"] = bool(data.get("enabled", True))
    _persist_runtime_config()
    log.info(f"[VoiceVerify] {'Enabled' if RUNTIME_CONFIG['voice_verification_enabled'] else 'Disabled'}")
    return {"status": "success", "enabled": RUNTIME_CONFIG["voice_verification_enabled"]}

@app.post("/api/admin/set-interview-voice")
async def set_interview_voice(data: dict, _=Depends(require_admin)):
    RUNTIME_CONFIG["tts_provider"] = data.get("provider", "deepgram")
    RUNTIME_CONFIG["tts_voice"] = data.get("voice", "")
    _persist_runtime_config()
    return {"ok": True, "provider": RUNTIME_CONFIG["tts_provider"], "voice": RUNTIME_CONFIG["tts_voice"]}

@app.post("/api/admin/test-tts")
async def test_tts(data: dict, _=Depends(require_admin)):
    text = data.get("text", "")
    provider = data.get("provider", RUNTIME_CONFIG["tts_provider"])
    voice = data.get("voice", RUNTIME_CONFIG["tts_voice"])
    old_p, old_v = RUNTIME_CONFIG["tts_provider"], RUNTIME_CONFIG["tts_voice"]
    RUNTIME_CONFIG["tts_provider"], RUNTIME_CONFIG["tts_voice"] = provider, voice
    t0 = time.time()
    audio, tts_ms = synthesize_speech(text)
    RUNTIME_CONFIG["tts_provider"], RUNTIME_CONFIG["tts_voice"] = old_p, old_v
    return {"audio": audio, "latency_ms": tts_ms}

@app.get("/api/admin/voice-library")
async def voice_library(_=Depends(require_admin)):
    return {"voices": []}

@app.post("/api/admin/clone-voice")
async def clone_voice(_=Depends(require_admin)):
    return {"ok": False, "error": "Not supported in simple mode"}

@app.post("/api/playground/tts")
async def playground_tts(data: dict, _=Depends(require_admin)):
    text = data.get("text", "")
    audio, tts_ms = synthesize_speech(text)
    return {"audio": audio, "tts_ms": tts_ms}


# ── Admin: Prompt Playground ─────────────────────────────────────────────

@app.post("/api/admin/prompt-playground")
def prompt_playground(data: dict, _=Depends(require_admin)):
    prompt_text = data.get("prompt", "")
    messages = data.get("messages", [])
    model_id = data.get("model_id", RUNTIME_CONFIG["qgen_model"])
    temperature = data.get("temperature", 0.3)
    max_tokens = data.get("max_tokens", 600)
    system_prompt = data.get("system_prompt", "")

    msgs = []
    if system_prompt:
        msgs.append({"role": "system", "content": system_prompt})

    # Multi-turn chat mode: frontend sends messages array
    if messages:
        msgs.extend(messages)
    elif prompt_text:
        msgs.append({"role": "user", "content": prompt_text})
    else:
        return {"status": "error", "error": "No prompt or messages provided", "latency_ms": 0, "model": model_id}

    t0 = time.time()
    try:
        raw, usage = call_llm(msgs, model_id=model_id, temperature=temperature, max_tokens=max_tokens)
        # Try to parse as JSON for eval prompts
        parsed = safe_json(raw)
        result = {"status": "success", "raw_response": raw, "latency_ms": round((time.time() - t0) * 1000), "model": model_id,
                  "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"], "cost_usd": usage["cost_usd"]}
        if parsed:
            result["parsed_json"] = parsed
        return result
    except Exception as e:
        return {"status": "error", "error": str(e), "latency_ms": round((time.time() - t0) * 1000), "model": model_id}


# ── Admin: Anti-cheat Config ────────────────────────────────────────────

@app.get("/api/admin/anticheat-config")
async def get_anticheat_config(_=Depends(require_admin)):
    return {"features": ANTICHEAT_FEATURES}

@app.post("/api/admin/anticheat-config")
async def set_anticheat_config(data: dict, _=Depends(require_admin)):
    for key, enabled in data.items():
        if key in ANTICHEAT_FEATURES and isinstance(enabled, bool):
            ANTICHEAT_FEATURES[key]["enabled"] = enabled
    return {"status": "success", "features": ANTICHEAT_FEATURES}


# ── Admin: User Quota Management ─────────────────────────────────────────

@app.get("/api/admin/interview-settings")
async def get_interview_settings(_=Depends(require_admin)):
    _sync_runtime_config()
    return {"settings": {k: _setting(k) for k in INTERVIEW_SETTINGS},
            "limits": {k: {"default": d, "min": lo, "max": hi} for k, (d, lo, hi) in INTERVIEW_SETTINGS.items()}}


@app.post("/api/admin/interview-settings")
async def save_interview_settings(data: dict, _=Depends(require_admin)):
    """Any subset of the INTERVIEW_SETTINGS keys (whole numbers)."""
    _sync_runtime_config()
    updates = {}
    for key, value in data.items():
        if key not in INTERVIEW_SETTINGS:
            raise HTTPException(400, f"Unknown setting: {key}")
        _, lo, hi = INTERVIEW_SETTINGS[key]
        if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
            raise HTTPException(400, f"{key} must be a whole number from {lo} to {hi}")
        updates[key] = value
    if not updates:
        raise HTTPException(400, "No settings given")
    RUNTIME_CONFIG.update(updates)
    _persist_runtime_config()
    log.info(f"[Admin] Interview settings updated: {updates}")
    return {"ok": True, "settings": {k: _setting(k) for k in INTERVIEW_SETTINGS}}


# ── Curriculum key points (Admin → Curriculum) ─────────────────────────────────────
@app.get("/api/admin/curriculum")
async def admin_curriculum(_=Depends(require_admin)):
    """Every domain's active sub-topics with their key points: the trainer-edited version if
    saved (with status / note / who / when), else the draft from curriculum_points.py."""
    if curriculum is None:
        raise HTTPException(503, "Curriculum unavailable")
    review = _curriculum_review(force=True)
    domains = []
    for dom in curriculum.CURRICULA:
        modules = {}
        for sid in curriculum.SUBTOPICS[dom]:
            e = review.get(sid) or {}
            modules.setdefault(curriculum.module_of(sid), []).append({
                "id": sid, "name": sid.split(" / ", 1)[1],
                "points": e.get("points") or curriculum.key_points(sid),
                "draft_points": curriculum.key_points(sid),
                "status": e.get("status", "draft"), "note": e.get("note", ""),
                "edited": bool(e.get("points")) and e.get("points") != curriculum.key_points(sid),
                "updated_by": e.get("updated_by", ""), "updated_at": e.get("updated_at", "")})
        domains.append({"domain": dom, "label": curriculum.LABELS.get(dom, dom),
                        "modules": [{"module": m, "subtopics": s} for m, s in modules.items()]})
    return {"domains": domains, "statuses": list(CURRICULUM_REVIEW_STATUSES)}


@app.post("/api/admin/curriculum/points")
async def admin_curriculum_save(data: dict, user=Depends(require_admin)):
    """Save one sub-topic's key points + review status + note. Body: {subtopic, points: [str],
    status: draft|approved|needs_change, note}. Interviews use the new points within 60 s."""
    if curriculum is None:
        raise HTTPException(503, "Curriculum unavailable")
    sid = str(data.get("subtopic", ""))
    if not any(sid in subs for subs in curriculum.SUBTOPICS.values()):
        raise HTTPException(400, "Unknown sub-topic")
    points = data.get("points")
    if not isinstance(points, list):
        raise HTTPException(400, "points must be a list")
    points = [re.sub(r"\s+", " ", str(p)).strip() for p in points]
    points = [p for p in points if p]
    if not 1 <= len(points) <= 8 or any(len(p) > 200 for p in points):
        raise HTTPException(400, "Give 1 to 8 key points, each at most 200 characters")
    status = data.get("status", "draft")
    if status not in CURRICULUM_REVIEW_STATUSES:
        raise HTTPException(400, f"status must be one of {', '.join(CURRICULUM_REVIEW_STATUSES)}")
    note = str(data.get("note", "")).strip()[:500]
    entry = {"points": points, "status": status, "note": note,
             "updated_by": (user or {}).get("sub", "admin"),
             "updated_at": datetime.now(tz=timezone.utc).isoformat(timespec="seconds")}
    if not database.set_app_config_entry(CURRICULUM_REVIEW_KEY, sid, entry):
        raise HTTPException(500, "Could not save")
    _curriculum_review(force=True)
    log.info(f"[Curriculum] {entry['updated_by']} saved {sid} ({status}, {len(points)} points)")
    return {"ok": True, "entry": entry}


@app.post("/api/admin/curriculum/reset")
async def admin_curriculum_reset(data: dict, user=Depends(require_admin)):
    """Drop a sub-topic's saved review: it goes back to the draft points and 'draft' status."""
    sid = str(data.get("subtopic", ""))
    if curriculum is None or not any(sid in subs for subs in curriculum.SUBTOPICS.values()):
        raise HTTPException(400, "Unknown sub-topic")
    if not database.delete_app_config_entry(CURRICULUM_REVIEW_KEY, sid):
        raise HTTPException(500, "Could not reset")
    _curriculum_review(force=True)
    log.info(f"[Curriculum] {(user or {}).get('sub', 'admin')} reset {sid} to the draft")
    return {"ok": True, "points": curriculum.key_points(sid)}


def _interview_quota_row(email, mode: str = "mock"):
    used, limit = _interview_usage(email, mode)
    return {"email": email, "interview_type": "hr" if mode == hr_interview.MODE else "technical",
            "used": used, "limit": limit, "remaining": max(0, limit - used)}


@app.get("/api/admin/interview-quota-list")
async def admin_interview_quota_list(_=Depends(require_admin), limit: int = 500):
    students = []
    for r in database.list_interview_usage(limit=limit):
        lim = r["max_interviews"] if r["max_interviews"] is not None else _default_interview_limit()
        students.append({
            "email": r["email"],
            "used": r["used"],
            "limit": lim,
            "remaining": max(0, lim - r["used"]),
            "missed_slots": r["missed_slots"],
            "custom_limit": r["max_interviews"] is not None,
            "reset_at": r["reset_at"],
            "last_interview_at": r["last_interview_at"],
        })
    return {"default_limit": _default_interview_limit(), "students": students}


@app.post("/api/admin/interview-quota-reset")
async def admin_interview_quota_reset(data: dict, _=Depends(require_admin)):
    email = _norm_email(data.get("email"))
    if not email:
        raise HTTPException(400, "email is required")
    if not database.admin_reset_interviews(email):
        raise HTTPException(500, "Reset failed")
    return {"ok": True, **_interview_quota_row(email)}


@app.post("/api/admin/interview-quota-set-limit")
async def admin_interview_quota_set_limit(data: dict, _=Depends(require_admin)):
    """limit: non-negative integer, or null to go back to the global default.
    interview_type: "technical" (default) or "hr" — which of the student's two limits to set."""
    email = _norm_email(data.get("email"))
    limit = data.get("limit")
    mode = _parse_interview_type(str(data.get("interview_type") or ""))
    if not email:
        raise HTTPException(400, "email is required")
    if not mode:
        raise HTTPException(400, "interview_type must be 'technical' or 'hr'")
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0):
        raise HTTPException(400, "limit must be a non-negative integer, or null for the default")
    if not database.admin_set_interview_limit(email, limit, hr=mode == hr_interview.MODE):
        raise HTTPException(500, "Update failed")
    return {"ok": True, **_interview_quota_row(email, mode)}


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/api/admin/interview-quota-consume")
async def admin_interview_quota_consume(data: dict, _=Depends(require_admin)):
    """Record one used attempt without an interview (e.g. a missed LMS booking).
    Body: {email, ref, reason?="missed_slot", occurred_at?=ISO timestamp (default now)}.
    Idempotent on ref. 409 (remaining 0) when the student has no attempts left."""
    email = _norm_email(data.get("email"))
    ref = str(data.get("ref") or "").strip()
    reason = str(data.get("reason") or "missed_slot").strip()
    if not _EMAIL_RE.match(email):
        raise HTTPException(400, "A valid email is required")
    if not ref or len(ref) > 200:
        raise HTTPException(400, "ref is required (max 200 characters)")
    if len(reason) > 50:
        raise HTTPException(400, "reason must be at most 50 characters")

    now = datetime.now(timezone.utc)
    occurred_at = now
    if data.get("occurred_at") is not None:
        try:
            occurred_at = datetime.fromisoformat(str(data["occurred_at"]).replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(400, "occurred_at must be an ISO 8601 timestamp")
        if occurred_at.tzinfo is None:
            raise HTTPException(400, "occurred_at must include a timezone (e.g. Z or +05:30)")
        occurred_at = min(occurred_at, now)  # a future time would dodge the next reset

    try:
        if database.consumption_exists(ref):
            return {"ok": True, "already_recorded": True, **_interview_quota_row(email)}
        row = _interview_quota_row(email)
        if row["remaining"] <= 0:
            return JSONResponse(status_code=409, content={
                "ok": False, "detail": "No interview attempts left; nothing recorded.",
                "already_recorded": False, **row, "remaining": 0})
        inserted = database.record_consumption(email, ref, reason, occurred_at)
    except Exception as e:
        log.error(f"[Limit] consume failed for {email} ref={ref}: {e}")
        raise HTTPException(500, "Could not record the attempt")
    return {"ok": True, "already_recorded": not inserted, **_interview_quota_row(email)}


# ── Admin: Sessions ──────────────────────────────────────────────────────

def _build_pq_by_num(evaluation: dict) -> dict:
    """Build a mapping from question number to per_question eval entry.
    Maps both main question numbers and their follow-up question numbers
    to the same parent entry so grouped scores apply correctly."""
    pq_by_num = {}
    for item in evaluation.get("per_question", []) or []:
        try:
            pq_by_num[int(item.get("q"))] = item
            for fq in item.get("followup_qs", []) or []:
                try:
                    pq_by_num[int(fq)] = item
                except (TypeError, ValueError):
                    pass
        except (TypeError, ValueError):
            continue
    return pq_by_num


@app.get("/api/admin/sessions")
def admin_sessions(_=Depends(require_admin)):
    session_list = []
    for sid, s in sessions.items():
        resume = s.get("resume", {})
        evaluation = s.get("evaluation") or {}
        overall_score = evaluation.get("overall_score")

        # Calculate trajectory dynamically if not set
        pq_by_num = _build_pq_by_num(evaluation)
        scores = [item.get("score") for item in (evaluation.get("per_question", []) or []) if isinstance(item.get("score"), (int, float))]

        # Prefer the mean of the granular per-question scores over the LLM's
        # single top-level "overall_score" integer -- the latter is a coarse
        # 0-10 gut call that only ever lands on multiples of 10 once scaled
        # (60, 40, 50, ...). Averaging several per-question 0-10 scores gives
        # a real, evidence-grounded decimal (e.g. 65, 43, 66).
        avg_score = None
        if scores:
            avg_score = round(sum(scores) / len(scores) * 10, 1)
        elif isinstance(overall_score, (int, float)):
            avg_score = int(overall_score * 10)

        anticheat_log = s.get("anticheat_log", [])
        signal_count = len(anticheat_log)
        trajectory = s.get("trajectory", "stable")
        if trajectory == "unknown" or not trajectory:
            if len(scores) >= 2:
                first = sum(scores[:len(scores)//2]) / (len(scores)//2)
                last = sum(scores[len(scores)//2:]) / (len(scores) - len(scores)//2)
                if last - first > 0.8:
                    trajectory = "rising"
                elif first - last > 0.8:
                    trajectory = "falling"
                elif sum(scores)/len(scores) >= 7.5:
                    trajectory = "flat_strong"
                else:
                    trajectory = "stable"
            else:
                trajectory = "stable"
        
        # Calculate duration. Only fall back to "now" for sessions that are
        # actually still running -- a session already marked "ended" with no
        # ended_at recorded (e.g. an old stale-sweep bug) has no real end time
        # to compute against, so leave it unknown rather than showing
        # "time since it started, as of whenever this page happened to load".
        duration_minutes = s.get("duration_minutes")
        if duration_minutes is None and s.get("started_at") and s.get("phase") != "ended":
            end_time = s.get("ended_at", time.time())
            duration_minutes = round((end_time - s["started_at"]) / 60, 2)

        session_list.append({
            "session_id": sid,
            "id": sid,
            "resume": resume,
            "phase": s.get("phase", ""),
            "turn": s.get("turn", 0),
            "mode": s.get("mode", "mock"),
            "started_at": s.get("started_at", 0),
            "difficulty_level": s.get("difficulty_level", 1),
            "candidate_name": resume.get("candidate_name", "Candidate"),
            "domain": resume.get("domain", "VLSI"),
            "level": resume.get("level", "unknown"),
            "avg_score": avg_score,
            "signal_count": signal_count,
            "trajectory": trajectory,
            "smooth_talker": s.get("smooth_talker", False),
            "anticheat_count": len(anticheat_log),
            "duration_minutes": duration_minutes,
        })
    session_list.sort(key=lambda s: s.get("started_at", 0), reverse=True)
    return session_list


# Preferred display order for cost/latency breakdowns. Any step present in the
# logs but not listed here (e.g. a newly-added cost source) is still shown,
# appended alphabetically — so the admin cost view never silently drops a step.
_OBS_STEP_ORDER = [
    "LLM_greeting", "LLM_question", "LLM_expected_points", "LLM_tag_classify",
    "LLM_ai_detect", "LLM_reply_check", "LLM_stop_agent", "LLM_stt_fix", "LLM_evaluation",
    "STT", "TTS", "TTS_greeting", "Rekognition",
]

def _ordered_obs_steps(logs):
    """Every distinct step in the logs, known ones first (in display order),
    then any unknown steps alphabetically. Keeps the breakdown complete."""
    seen = {l.get("step") for l in logs if l.get("step")}
    known = [s for s in _OBS_STEP_ORDER if s in seen]
    extra = sorted(s for s in seen if s not in _OBS_STEP_ORDER)
    return known + extra


def _build_session_obs(sid, session):
    """Build observability summary for a single session with cost tracking."""
    logs = session.get("obs_log", [])
    total = len(logs)
    success = sum(1 for l in logs if l.get("status") == "success")
    latencies = [l["latency_ms"] for l in logs if l.get("latency_ms")]
    avg_lat = round(sum(latencies) / len(latencies)) if latencies else 0
    total_cost = sum(l.get("cost_usd", 0) for l in logs)
    total_input_tokens = sum(l.get("input_tokens", 0) for l in logs)
    total_output_tokens = sum(l.get("output_tokens", 0) for l in logs)
    by_step = {}
    for step in _ordered_obs_steps(logs):
        step_logs = [l for l in logs if l.get("step") == step]
        step_lats = [l["latency_ms"] for l in step_logs if l.get("latency_ms")]
        step_cost = sum(l.get("cost_usd", 0) for l in step_logs)
        step_in = sum(l.get("input_tokens", 0) for l in step_logs)
        step_out = sum(l.get("output_tokens", 0) for l in step_logs)
        step_chars = sum(l.get("chars", 0) for l in step_logs)
        if step_lats or step_cost > 0:
            by_step[step] = {
                "calls": len(step_lats),
                "avg_ms": round(sum(step_lats) / len(step_lats)) if step_lats else 0,
                "cost_usd": round(step_cost, 6),
                "input_tokens": step_in,
                "output_tokens": step_out,
                "chars": step_chars,
            }
    return {
        "session_id": sid, "total_calls": total, "success_calls": success,
        "failure_calls": total - success, "total_cost_usd": round(total_cost, 6),
        "total_input_tokens": total_input_tokens, "total_output_tokens": total_output_tokens,
        "avg_latency_ms": avg_lat, "step_breakdown": by_step,
    }

@app.post("/api/admin/rerun-eval/{sid}")
def admin_rerun_eval(sid: str, _=Depends(require_admin)):
    """Re-run evaluation for a session, clearing any previous result."""
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, "Session not found")
    # Clear previous evaluation so it re-runs
    session.pop("evaluation", None)
    if sid in _eval_locks:
        del _eval_locks[sid]
    sessions[sid] = session
    # Run evaluation
    result = evaluate_interview(session)
    return {"status": result.get("status"), "score": result.get("overall_score"),
            "recommendation": result.get("recommendation")}


@app.get("/api/admin/session/{sid}")
def admin_session_detail(sid: str, _=Depends(require_admin)):
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, "Session not found")
    # Map per-question eval scores back onto turns. evaluate_interview numbers the
    # transcript [Q1], [Q2]... over conversation entries that have a question, so we
    # reproduce that exact counter here and look up each item by its "q" number.
    # Use a copy so we don't mutate session state on read.
    evaluation = dict(session.get("evaluation", {}) or {})
    if evaluation.get("per_question"):
        evaluation["per_question"] = _enforce_followup_grouping(session, evaluation["per_question"])
    pq_by_num = _build_pq_by_num(evaluation)

    topic_cache_dirty = False

    def _get_question_topic(entry: dict) -> str:
        """Classify via gpt-5-nano, caching the result onto the conversation
        entry so repeat page loads don't re-call the LLM for the same question."""
        nonlocal topic_cache_dirty
        cached = entry.get("topic")
        if cached:
            return cached
        topic = _classify_topic_dynamic(entry.get("question", ""))
        entry["topic"] = topic
        topic_cache_dirty = True
        return topic

    # Build set of follow-up question numbers and their parent mappings
    followup_nums = set()
    followup_parent = {}  # followup_q_num -> parent_q_num
    for item in evaluation.get("per_question", []) or []:
        parent_q = item.get("q")
        for fq in item.get("followup_qs", []) or []:
            try:
                followup_nums.add(int(fq))
                followup_parent[int(fq)] = int(parent_q)
            except (TypeError, ValueError):
                pass

    turn_log = []
    qnum = 0
    qnum_to_turn = {}
    for entry in session.get("conversation", []):
        has_q = bool((entry.get("question") or "").strip())
        if has_q:
            qnum += 1
            qnum_to_turn[qnum] = entry.get("turn", 0)
        pq = pq_by_num.get(qnum) if has_q else None
        comment = (pq or {}).get("comment", "")

        # Calculate quadrant dynamically
        qd = ""
        if pq:
            score_val = pq.get("score")
            if score_val is not None:
                if score_val >= 8:
                    qd = "genuine_expert"
                elif score_val >= 5:
                    qd = "genuine_nervous"
                else:
                    qd = "dangerous_fake"
            else:
                qd = "unknown"

        turn = entry.get("turn", 0)
        difficulty = "basic"
        if turn >= 13:
            difficulty = "expert"
        elif turn >= 9:
            difficulty = "advanced"
        elif turn >= 5:
            difficulty = "intermediate"
        elif turn >= 2:
            difficulty = "basic"
        else:
            difficulty = "foundational"

        parent_qnum = followup_parent.get(qnum)
        turn_log.append({
            "turn": turn,
            "phase": "interview",
            "question": entry.get("question", ""),
            "answer": entry.get("answer", ""),
            "question_type": "technical" if has_q else "interview",
            "topic": _get_question_topic(entry) if has_q else "",
            "difficulty": difficulty,
            "score": (pq or {}).get("score", ""),
            "quality": "graded" if pq else "",
            "accuracy": "correct" if pq and pq.get("score", 0) >= 7 else "partial" if pq and pq.get("score", 0) >= 4 else "incorrect" if pq else "",
            "quadrant": qd,
            "notes": comment,
            "word_count": len((entry.get("answer") or "").split()),
            "answer_duration_sec": 0,
            "score_reasoning": comment,
            "missing_points": (pq or {}).get("missing_points", []),
            "level_gap": 0,
            "behavioral_flags": [],
            "ai_detection": entry.get("ai_detection", {}),
            "is_followup": qnum in followup_nums,
            "followup_of": qnum_to_turn.get(parent_qnum) if parent_qnum else None,
        })

    if topic_cache_dirty:
        sessions[sid] = session

    # Calculate trajectory (use per_question directly to avoid duplicates from follow-up mapping)
    scores = [item.get("score") for item in (evaluation.get("per_question", []) or []) if isinstance(item.get("score"), (int, float))]
    trajectory = "stable"
    if len(scores) >= 2:
        first = sum(scores[:len(scores)//2]) / (len(scores)//2)
        last = sum(scores[len(scores)//2:]) / (len(scores) - len(scores)//2)
        if last - first > 0.8:
            trajectory = "rising"
        elif first - last > 0.8:
            trajectory = "falling"
        elif sum(scores)/len(scores) >= 7.5:
            trajectory = "flat_strong"
        else:
            trajectory = "stable"

    return {
        "session_id": sid,
        "resume": session.get("resume", {}),
        "phase": session.get("phase", ""),
        "turn": session.get("turn", 0),
        "difficulty_level": session.get("difficulty_level", 1),
        "trajectory": trajectory,
        "turn_log": turn_log,
        "anticheat_log": session.get("anticheat_log", []),
        "contradiction_log": [],
        "recovery_log": [],
        "notable_moments": [],
        "genuine_signals": [],
        "suspicion_events": [],
        "raw_scores": [],
        "topics_covered": [],
        "expert_reviews": [],
        "eval_model": RUNTIME_CONFIG.get("eval_model", "gpt-4o-mini"),
        "qgen_model": RUNTIME_CONFIG.get("qgen_model", "gpt-4o-mini"),
        "evaluation": session.get("evaluation", {}),
        "observability": _build_session_obs(sid, session),
    }


# ── Share Links (read-only review access) ────────────────────────────────

@app.post("/api/admin/share-link")
async def create_share_link(data: dict, request: Request, _=Depends(require_admin)):
    """Generate a read-only share link for a session's expert review."""
    sid = data.get("session_id")
    if not sid:
        raise HTTPException(400, "session_id required")
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, "Session not found")
    expiry_hours = data.get("expiry_hours", 72)  # default 3 days
    token = jwt.encode({
        "type": "share",
        "sid": sid,
        "exp": datetime.now(tz=timezone.utc) + timedelta(hours=expiry_hours),
    }, JWT_SECRET, algorithm="HS256")
    host = request.headers.get("host", request.base_url.hostname)
    scheme = request.headers.get("x-forwarded-proto", "https")
    url = f"{scheme}://{host}/review/{token}"
    log.info(f"[Share] Created share link for session {sid[:8]} (expires in {expiry_hours}h)")
    return {"url": url, "token": token, "expires_hours": expiry_hours}


@app.get("/api/shared/session/{token}")
async def get_shared_session(token: str):
    """Public endpoint: return session detail for a valid share token (read-only)."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        if payload.get("type") != "share":
            raise HTTPException(403, "Invalid share token")
    except JWTError:
        raise HTTPException(403, "Share link expired or invalid")

    sid = payload["sid"]
    session = sessions.get(sid)
    if not session and database.is_available():
        session = database.get_active_session(sid)
    if not session:
        raise HTTPException(404, "Session not found")

    # Reuse admin session detail logic but strip sensitive fields.
    # Copy so we don't mutate session state on read.
    evaluation = dict(session.get("evaluation", {}) or {})
    if evaluation.get("per_question"):
        evaluation["per_question"] = _enforce_followup_grouping(session, evaluation["per_question"])
    pq_by_num = _build_pq_by_num(evaluation)

    # Build follow-up tracking
    followup_nums_lms = set()
    followup_parent_lms = {}
    for item in evaluation.get("per_question", []) or []:
        parent_q = item.get("q")
        for fq in item.get("followup_qs", []) or []:
            try:
                followup_nums_lms.add(int(fq))
                followup_parent_lms[int(fq)] = int(parent_q)
            except (TypeError, ValueError):
                pass

    turn_log = []
    qnum = 0
    qnum_to_turn_lms = {}
    for entry in session.get("conversation", []):
        has_q = bool((entry.get("question") or "").strip())
        if has_q:
            qnum += 1
            qnum_to_turn_lms[qnum] = entry.get("turn", 0)
        pq = pq_by_num.get(qnum) if has_q else None

        parent_qnum = followup_parent_lms.get(qnum)
        turn_log.append({
            "turn": entry.get("turn", 0),
            "question": entry.get("question", ""),
            "answer": entry.get("answer", ""),
            "topic": entry.get("topic", ""),
            "score": (pq or {}).get("score", ""),
            "notes": (pq or {}).get("comment", ""),
            "missing_points": (pq or {}).get("missing_points", []),
            "is_followup": qnum in followup_nums_lms,
            "followup_of": qnum_to_turn_lms.get(parent_qnum) if parent_qnum else None,
        })

    resume = session.get("resume", {}) or {}
    return {
        "session_id": sid,
        "candidate_name": resume.get("candidate_name", "Candidate"),
        "domain": resume.get("domain", ""),
        "level": resume.get("level", ""),
        "turn": session.get("turn", 0),
        "phase": session.get("phase", ""),
        "turn_log": turn_log,
        "evaluation": {
            "overall_score": evaluation.get("overall_score"),
            "recommendation": evaluation.get("recommendation"),
            "level_fit": evaluation.get("level_fit"),
            "verdict": evaluation.get("verdict"),
            "communication_score": evaluation.get("communication_score"),
            "communication": evaluation.get("communication"),
            "strengths": evaluation.get("strengths", []),
            "weaknesses": evaluation.get("weaknesses", []),
            "topic_breakdown": evaluation.get("topic_breakdown", []),
            "summary": evaluation.get("summary", ""),
            "per_question": evaluation.get("per_question", []),
        },
    }


# ── Admin: Observability ─────────────────────────────────────────────────

@app.get("/api/observability/summary")
def obs_summary(window: int = 86400, _=Depends(require_admin)):
    cutoff = time.time() - window
    all_logs = []
    for s in sessions.values():
        if s.get("started_at", 0) >= cutoff:
            all_logs.extend(s.get("obs_log", []))

    total = len(all_logs)
    success = sum(1 for l in all_logs if l.get("status") == "success")
    failures = total - success
    latencies = [l["latency_ms"] for l in all_logs if l.get("latency_ms")]
    avg_lat = round(sum(latencies) / len(latencies)) if latencies else 0
    total_cost = sum(l.get("cost_usd", 0) for l in all_logs)
    total_input_tokens = sum(l.get("input_tokens", 0) for l in all_logs)
    total_output_tokens = sum(l.get("output_tokens", 0) for l in all_logs)

    # Step breakdown
    by_step = {}
    for step in _ordered_obs_steps(all_logs):
        step_logs = [l for l in all_logs if l.get("step") == step]
        step_lats = sorted([l["latency_ms"] for l in step_logs if l.get("latency_ms")])
        if step_lats:
            p50 = step_lats[len(step_lats) // 2]
            p95 = step_lats[min(len(step_lats) - 1, int(len(step_lats) * 0.95))]
            avg = round(sum(step_lats) / len(step_lats))
        else:
            p50 = p95 = avg = 0
        step_cost = sum(l.get("cost_usd", 0) for l in step_logs)
        step_in = sum(l.get("input_tokens", 0) for l in step_logs)
        step_out = sum(l.get("output_tokens", 0) for l in step_logs)
        step_chars = sum(l.get("chars", 0) for l in step_logs)
        if step_lats or step_cost > 0:
            by_step[step] = {
                "calls": len(step_logs),
                "failures": sum(1 for l in step_logs if l.get("status") != "success"),
                "p50": p50, "p95": p95, "avg": avg,
                "cost_usd": round(step_cost, 6),
                "input_tokens": step_in, "output_tokens": step_out, "chars": step_chars,
            }

    return {
        "total_calls": total, "success_calls": success, "failure_calls": failures,
        "total_cost_usd": round(total_cost, 6), "avg_latency_ms": avg_lat,
        "total_input_tokens": total_input_tokens, "total_output_tokens": total_output_tokens,
        "success_rate_pct": round(success / total * 100, 1) if total else 100,
        "by_step": by_step,
        "recent_errors": [],
    }

@app.get("/api/observability/logs")
def obs_logs(limit: int = 500, _=Depends(require_admin)):
    all_logs = []
    for sid, s in sessions.items():
        for log in s.get("obs_log", []):
            all_logs.append({
                "ts_str": datetime.fromtimestamp(log.get("ts", s.get("started_at", 0))).strftime("%H:%M:%S"),
                "session_id": sid,
                "step": log.get("step", ""),
                "model": log.get("model", ""),
                "latency_ms": log.get("latency_ms"),
                "input_tokens": log.get("input_tokens", 0),
                "output_tokens": log.get("output_tokens", 0),
                "chars": log.get("chars", 0),
                "cost_usd": log.get("cost_usd", 0),
                "status": log.get("status", "success"),
                "error": log.get("error"),
            })
    return all_logs[-limit:]


@app.get("/api/cost/breakdown")
def api_cost_breakdown(days: int = 30, _=Depends(require_admin)):
    """API cost breakdown by service type (LLM, STT, TTS, Rekognition) and provider/model."""
    cutoff = time.time() - (days * 86400)
    all_logs = []
    session_costs = []
    for sid, s in sessions.items():
        if s.get("started_at", 0) < cutoff:
            continue
        logs = s.get("obs_log", [])
        all_logs.extend(logs)
        sess_cost = sum(l.get("cost_usd", 0) for l in logs)
        if sess_cost > 0:
            email = s.get("resume", {}).get("email", "unknown")
            session_costs.append({
                "session_id": sid,
                "email": email,
                "date": datetime.fromtimestamp(s.get("started_at", 0)).strftime("%Y-%m-%d %H:%M"),
                "total_cost_usd": round(sess_cost, 6),
            })

    def _classify(step):
        s = step.upper()
        if s.startswith("LLM"):
            return "llm"
        if s.startswith("STT"):
            return "stt"
        if s.startswith("TTS"):
            return "tts"
        if "REKOGNITION" in s or "REKOG" in s:
            return "rekognition"
        return "other"

    llm = {"total_cost": 0, "total_calls": 0, "input_tokens": 0, "output_tokens": 0, "by_model": {}}
    stt = {"total_cost": 0, "total_calls": 0, "input_tokens": 0, "output_tokens": 0, "chars": 0, "by_model": {}}
    tts = {"total_cost": 0, "total_calls": 0, "chars": 0, "by_model": {}}
    rekog = {"total_cost": 0, "total_calls": 0}
    grand_total = 0

    for l in all_logs:
        cost = l.get("cost_usd", 0)
        model = l.get("model", "unknown")
        cat = _classify(l.get("step", ""))
        grand_total += cost

        if cat == "llm":
            llm["total_cost"] += cost
            llm["total_calls"] += 1
            llm["input_tokens"] += l.get("input_tokens", 0)
            llm["output_tokens"] += l.get("output_tokens", 0)
            m = llm["by_model"].setdefault(model, {"cost": 0, "calls": 0, "input_tokens": 0, "output_tokens": 0})
            m["cost"] += cost
            m["calls"] += 1
            m["input_tokens"] += l.get("input_tokens", 0)
            m["output_tokens"] += l.get("output_tokens", 0)

        elif cat == "stt":
            stt["total_cost"] += cost
            stt["total_calls"] += 1
            stt["input_tokens"] += l.get("input_tokens", 0)
            stt["output_tokens"] += l.get("output_tokens", 0)
            stt["chars"] += l.get("chars", 0)
            m = stt["by_model"].setdefault(model, {"cost": 0, "calls": 0, "chars": 0})
            m["cost"] += cost
            m["calls"] += 1
            m["chars"] += l.get("chars", 0)

        elif cat == "tts":
            tts["total_cost"] += cost
            tts["total_calls"] += 1
            tts["chars"] += l.get("chars", 0)
            m = tts["by_model"].setdefault(model, {"cost": 0, "calls": 0, "chars": 0})
            m["cost"] += cost
            m["calls"] += 1
            m["chars"] += l.get("chars", 0)

        elif cat == "rekognition":
            rekog["total_cost"] += cost
            rekog["total_calls"] += 1

    def _round_dict(d):
        for k, v in d.items():
            if isinstance(v, float):
                d[k] = round(v, 6)
            elif isinstance(v, dict):
                _round_dict(v)

    for bucket in (llm, stt, tts, rekog):
        _round_dict(bucket)

    session_costs.sort(key=lambda x: x["total_cost_usd"], reverse=True)

    return {
        "days": days,
        "grand_total_usd": round(grand_total, 6),
        "llm": llm,
        "stt": stt,
        "tts": tts,
        "rekognition": rekog,
        "top_sessions": session_costs[:20],
    }


@app.get("/api/cost/session/{sid}")
def api_cost_session(sid: str, _=Depends(require_admin)):
    """Per-interview cost breakdown by service type and each API call."""
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, "Session not found")

    logs = session.get("obs_log", [])
    email = session.get("resume", {}).get("email", "")
    domain = session.get("resume", {}).get("domain", "")
    turns = session.get("turn", 0)
    started = session.get("started_at", 0)
    duration = session.get("duration_minutes", 0)

    def _classify(step):
        s = step.upper()
        if s.startswith("LLM"):
            return "llm"
        if s.startswith("STT"):
            return "stt"
        if s.startswith("TTS"):
            return "tts"
        if "REKOGNITION" in s or "REKOG" in s:
            return "rekognition"
        return "other"

    llm = {"total_cost": 0, "calls": 0, "input_tokens": 0, "output_tokens": 0, "details": []}
    stt = {"total_cost": 0, "calls": 0, "input_tokens": 0, "output_tokens": 0, "chars": 0, "details": []}
    tts = {"total_cost": 0, "calls": 0, "chars": 0, "details": []}
    rekog = {"total_cost": 0, "calls": 0, "details": []}
    grand_total = 0

    for l in logs:
        cost = l.get("cost_usd", 0)
        model = l.get("model", "unknown")
        step = l.get("step", "")
        cat = _classify(step)
        grand_total += cost
        ts = l.get("ts", started)
        detail = {
            "step": step,
            "model": model,
            "cost_usd": round(cost, 6),
            "latency_ms": l.get("latency_ms", 0),
            "status": l.get("status", "success"),
            "time": datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "",
        }

        if cat == "llm":
            detail["input_tokens"] = l.get("input_tokens", 0)
            detail["output_tokens"] = l.get("output_tokens", 0)
            llm["total_cost"] += cost
            llm["calls"] += 1
            llm["input_tokens"] += l.get("input_tokens", 0)
            llm["output_tokens"] += l.get("output_tokens", 0)
            llm["details"].append(detail)

        elif cat == "stt":
            detail["chars"] = l.get("chars", 0)
            detail["input_tokens"] = l.get("input_tokens", 0)
            detail["output_tokens"] = l.get("output_tokens", 0)
            stt["total_cost"] += cost
            stt["calls"] += 1
            stt["input_tokens"] += l.get("input_tokens", 0)
            stt["output_tokens"] += l.get("output_tokens", 0)
            stt["chars"] += l.get("chars", 0)
            stt["details"].append(detail)

        elif cat == "tts":
            detail["chars"] = l.get("chars", 0)
            tts["total_cost"] += cost
            tts["calls"] += 1
            tts["chars"] += l.get("chars", 0)
            tts["details"].append(detail)

        elif cat == "rekognition":
            rekog["total_cost"] += cost
            rekog["calls"] += 1
            rekog["details"].append(detail)

    for bucket in (llm, stt, tts, rekog):
        bucket["total_cost"] = round(bucket["total_cost"], 6)

    return {
        "session_id": sid,
        "email": email,
        "domain": domain,
        "turns": turns,
        "duration_minutes": duration,
        "date": datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M") if started else "",
        "grand_total_usd": round(grand_total, 6),
        "llm": llm,
        "stt": stt,
        "tts": tts,
        "rekognition": rekog,
    }


@app.get("/api/cost/sessions")
def api_cost_sessions(days: int = 30, _=Depends(require_admin)):
    """List all interviews with their cost breakdown summary."""
    cutoff = time.time() - (days * 86400)
    results = []
    for sid, s in sessions.items():
        if s.get("started_at", 0) < cutoff:
            continue
        logs = s.get("obs_log", [])
        if not logs:
            continue
        llm_cost = stt_cost = tts_cost = rekog_cost = 0
        for l in logs:
            cost = l.get("cost_usd", 0)
            step = l.get("step", "").upper()
            if step.startswith("LLM"):
                llm_cost += cost
            elif step.startswith("STT"):
                stt_cost += cost
            elif step.startswith("TTS"):
                tts_cost += cost
            elif "REKOGNITION" in step:
                rekog_cost += cost
        total = llm_cost + stt_cost + tts_cost + rekog_cost
        if total > 0:
            results.append({
                "session_id": sid,
                "email": s.get("resume", {}).get("email", ""),
                "domain": s.get("resume", {}).get("domain", ""),
                "turns": s.get("turn", 0),
                "duration_minutes": s.get("duration_minutes", 0),
                "date": datetime.fromtimestamp(s.get("started_at", 0)).strftime("%Y-%m-%d %H:%M"),
                "total_cost_usd": round(total, 6),
                "llm_cost": round(llm_cost, 6),
                "stt_cost": round(stt_cost, 6),
                "tts_cost": round(tts_cost, 6),
                "rekognition_cost": round(rekog_cost, 6),
            })
    results.sort(key=lambda x: x["date"], reverse=True)
    return results


@app.get("/api/cost/total")
def api_cost_total(days: int = 30, _=Depends(require_admin)):
    """Total cost across ALL sessions from database (not just in-memory).
    Includes LLM, STT, TTS, Rekognition breakdown + per-session list."""
    result = database.get_cost_summary(days=days)
    if result is None:
        raise HTTPException(503, "Database unavailable or query failed")
    return result


# ── Admin: Expert Review ─────────────────────────────────────────────────

@app.post("/api/admin/review")
def submit_review(data: dict, _=Depends(require_admin)):
    review_id = f"R-{secrets.token_hex(4).upper()}"
    session_id = data.get("session_id", "")
    # admin.html sends question_turn / overall_feedback; turn_number / feedback kept for API callers.
    turn_number = int(data.get("question_turn", data.get("turn_number", 0)) or 0)

    session_data = database.get_active_session(session_id) if session_id else None
    ai_score = float(data.get("ai_score", 0))
    if ai_score == 0 and session_data:
        ev = session_data.get("evaluation", {})
        per_q = ev.get("per_question_scores") or ev.get("per_question", [])
        if isinstance(per_q, list) and turn_number < len(per_q):
            q_data = per_q[turn_number]
            if isinstance(q_data, dict):
                ai_score = float(q_data.get("score") or q_data.get("rating") or 0)

    ok = database.save_expert_review(
        review_id=review_id,
        session_id=session_id,
        turn_number=turn_number,
        reviewer_name=data.get("reviewer_name", "unknown"),
        reviewer_domain=data.get("reviewer_domain", ""),
        reviewer_expertise=data.get("reviewer_expertise", ""),
        ai_score=ai_score,
        human_score=float(data.get("human_score", 0)),
        verdict=data.get("verdict", ""),
        feedback=data.get("overall_feedback", data.get("feedback", "")),
        error_flags=data.get("error_flags"),
    )
    return {"ok": ok, "review_id": review_id}


@app.get("/api/admin/reviews")
def list_reviews(limit: int = 100, _=Depends(require_admin)):
    return database.list_expert_reviews(limit=limit)


@app.get("/api/admin/reviews/{session_id}")
def get_session_reviews(session_id: str, _=Depends(require_admin)):
    return database.list_expert_reviews(session_id=session_id)


# ── Comparison Analysis ──────────────────────────────────────────────────

@app.get("/api/comparison/{session_id}")
async def get_comparison_analysis(session_id: str, _=Depends(require_admin)):
    """
    Compare a session with the candidate's previous interview(s).
    Returns detailed analysis of improvements and areas still lagging.
    """
    # Get current session
    session = sessions.get(session_id)
    if not session and database.is_available():
        session = database.get_active_session(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    # Get candidate email
    email = session.get("resume", {}).get("email")
    if not email:
        raise HTTPException(400, "Session does not have candidate email")

    # Get previous sessions
    previous_sessions = get_candidate_previous(email, session.get("mode", "mock"))

    # Filter out the current session from history if it exists
    previous_sessions = [s for s in previous_sessions if s.get("session_id") != session_id]

    if not previous_sessions:
        return {
            "status": "no_history",
            "message": "This is the candidate's first interview. No comparison available."
        }

    # Perform comparison
    try:
        comparison = comparison_analysis.compare_interviews(
            current_session=session,
            previous_sessions=previous_sessions,
            openai_client=openai_client,
            model=RUNTIME_CONFIG.get("eval_model", "gpt-4o-mini")
        )
        log.info(f"[Comparison] Generated analysis for session {session_id[:8]}, candidate: {email}")
        return comparison
    except Exception as e:
        log.error(f"[Comparison] Failed to generate analysis: {e}")
        log.error(f"[Comparison] Error: {e}")
        raise HTTPException(500, "Failed to generate comparison")


@app.get("/api/comparison/{session_id}/report")
async def get_comparison_report(session_id: str, _=Depends(require_admin)):
    """
    Get a text-based comparison report for download or display.
    """
    # Get current session
    session = sessions.get(session_id)
    if not session and database.is_available():
        session = database.get_active_session(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    # Get candidate email
    email = session.get("resume", {}).get("email")
    if not email:
        raise HTTPException(400, "Session does not have candidate email")

    # Get previous sessions
    previous_sessions = get_candidate_previous(email, session.get("mode", "mock"))
    previous_sessions = [s for s in previous_sessions if s.get("session_id") != session_id]

    if not previous_sessions:
        report_text = "This is the candidate's first interview. No comparison available."
    else:
        try:
            comparison = comparison_analysis.compare_interviews(
                current_session=session,
                previous_sessions=previous_sessions,
                openai_client=openai_client,
                model=RUNTIME_CONFIG.get("eval_model", "gpt-4o-mini")
            )
            report_text = comparison_analysis.generate_comparison_report_text(comparison)
        except Exception as e:
            log.error(f"[Comparison] Failed to generate report: {e}")
            report_text = f"Error generating comparison report: {str(e)}"

    return Response(
        content=report_text,
        media_type="text/plain",
        headers={
            "Content-Disposition": f"attachment; filename=comparison_report_{session_id[:8]}.txt"
        }
    )


@app.post("/api/comparison/by-email")
async def get_comparison_by_email(data: dict, _=Depends(require_admin)):
    """
    Get comparison analysis for a candidate by email.
    Returns the most recent interview comparison.

    Request: {"email": "candidate@example.com"}
    """
    email = data.get("email", "").strip()
    if not email:
        raise HTTPException(400, "Email is required")

    # Get all sessions for this candidate
    previous_sessions = get_candidate_previous(email)

    if not previous_sessions:
        return {
            "status": "no_history",
            "message": f"No interview history found for {email}"
        }

    if len(previous_sessions) < 2:
        return {
            "status": "no_comparison",
            "message": f"Only one interview found for {email}. Need at least 2 interviews for comparison.",
            "interview_count": 1,
            "latest_session": previous_sessions[0]
        }

    # Get the most recent (current) session
    latest_summary = previous_sessions[-1]
    latest_session_id = latest_summary.get("session_id")

    # Try to load the full session data
    current_session = sessions.get(latest_session_id)
    if not current_session and database.is_available():
        current_session = database.get_active_session(latest_session_id)

    if not current_session:
        # If session not in active_sessions, reconstruct from summary
        return {
            "status": "session_archived",
            "message": f"Latest session {latest_session_id[:8]} is archived. Comparison not available.",
            "latest_session": latest_summary,
            "interview_count": len(previous_sessions)
        }

    # Get previous sessions (all except the latest)
    prev_sessions = previous_sessions[:-1]

    # Perform comparison
    try:
        comparison = comparison_analysis.compare_interviews(
            current_session=current_session,
            previous_sessions=prev_sessions,
            openai_client=openai_client,
            model="gpt-4o-mini"  # Use OpenAI model for comparison
        )
        comparison["email"] = email
        comparison["interview_count"] = len(previous_sessions)
        log.info(f"[Comparison] Generated analysis by email for {email}, {len(previous_sessions)} total interviews")
        return comparison
    except Exception as e:
        log.error(f"[Comparison] Failed to generate analysis for {email}: {e}")
        log.error(f"[Comparison] Error: {e}")
        raise HTTPException(500, "Failed to generate comparison")


@app.post("/api/lms/comparison")
async def lms_get_comparison(request: Request, data: dict):
    """
    LMS endpoint to get comparison analysis by email.
    Uses X-API-Key header for authentication (same as /api/lms/start).

    Request:
    {
      "email": "candidate@example.com"
    }
    """
    # Validate LMS API key
    api_key = request.headers.get("X-API-Key", "")
    if not LMS_API_KEY or api_key != LMS_API_KEY:
        raise HTTPException(401, "Invalid or missing API key")

    email = data.get("email", "").strip()
    if not email:
        raise HTTPException(400, "Email is required")

    # Get all sessions for this candidate
    previous_sessions = get_candidate_previous(email)

    if not previous_sessions:
        return {
            "status": "no_history",
            "message": f"No interview history found for {email}",
            "email": email,
            "interview_count": 0
        }

    if len(previous_sessions) < 2:
        return {
            "status": "no_comparison",
            "message": f"Only one interview found for {email}. Need at least 2 interviews for comparison.",
            "email": email,
            "interview_count": 1,
            "latest_session": previous_sessions[0]
        }

    # Get the most recent (current) session
    latest_summary = previous_sessions[-1]
    latest_session_id = latest_summary.get("session_id")

    # Try to load the full session data
    current_session = sessions.get(latest_session_id)
    if not current_session and database.is_available():
        current_session = database.get_active_session(latest_session_id)

    if not current_session:
        # If session not in active_sessions, return basic info
        return {
            "status": "session_archived",
            "message": f"Latest session {latest_session_id[:8]} is archived. Full comparison not available.",
            "email": email,
            "interview_count": len(previous_sessions),
            "latest_session": latest_summary,
            "score_history": [s.get("evaluation", {}).get("overall_score", 0) for s in previous_sessions]
        }

    # Get previous sessions (all except the latest)
    prev_sessions = previous_sessions[:-1]

    # Perform comparison
    try:
        comparison = comparison_analysis.compare_interviews(
            current_session=current_session,
            previous_sessions=prev_sessions,
            openai_client=openai_client,
            model="gpt-4o-mini"  # Use OpenAI model for comparison
        )
        comparison["email"] = email
        comparison["interview_count"] = len(previous_sessions)
        log.info(f"[LMS-Comparison] Generated for {email}, {len(previous_sessions)} total interviews")
        return comparison
    except Exception as e:
        log.error(f"[LMS-Comparison] Failed for {email}: {e}")
        log.error(f"[Comparison] Error: {e}")
        raise HTTPException(500, "Failed to generate comparison")


# ── Admin: Cognition AI (DISABLED) ─────────────────────────────────────
# cognition agent disabled — all endpoints commented out
# @app.get("/api/admin/cognition/signals")
# @app.get("/api/admin/cognition/summary")
# @app.get("/api/admin/cognition/diagnoses")
# @app.post("/api/admin/cognition/diagnoses/{diagnosis_id}")
# @app.post("/api/admin/cognition/trigger")


# ── Start ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    log.info(f"  LLM: {RUNTIME_CONFIG['qgen_model']}")
    log.info(f"  TTS: {RUNTIME_CONFIG['tts_provider']} / {RUNTIME_CONFIG['tts_voice']}")
    log.info(f"  STT: gpt-4o-mini-transcribe")
    log.info(f"  Bedrock: {'ready' if bedrock_client else 'not configured'}")
    log.info(f"  Grok: {'ready' if xai_client else 'not configured'}")
    log.info(f"  Redis cache: {'ready' if redis_cache.is_available() else 'not configured'}")
    # 2 workers to match the 2-core box. 4 workers oversubscribed CPU and, at
    # ~250MB RSS each, exhausted the 2GB RAM (with RAG + realtime + Postgres +
    # Redis co-located) → swapping → interview lag. Raise this only alongside a
    # bigger instance.
    uvicorn.run("main:app", host="0.0.0.0", port=8001, workers=2)
