"""Stage 3: write the narration for each silent window, one line per beat.

USE_MOCK selects between a real vision-model call and a mock that returns
canned short phrases. When real, config.DESCRIBE_PROVIDER picks Azure OpenAI
(GPT-5.6 through the Responses API, the production path) or Gemini (a
fallback for local testing). All paths share the same signature and return
type so downstream stages never branch on any of this.

Timing splits each silent window into beats (roughly one per shot). One
request per window shows the model every beat's frames, labelled by scene
number with its own word budget, and gets back one line per scene. A line is
spoken when its beat starts, so it must describe only that beat's frames; it
may be empty when nothing new happens, which leaves the soundtrack alone.

Each line also carries a delivery style from ARIA_STYLES. HD voices ignore it
(they infer emotion from the words themselves); the older AriaNeural voice
uses it through SSML express-as.
"""

import base64
import itertools
import json
import re
import time

import config
from pipeline.util import ARIA_STYLES, DEFAULT_NARRATION_STYLE, word_budget

MAX_RETRIES = 5
DEFAULT_RETRY_DELAY_SECONDS = 60  # used when the API doesn't tell us how long to wait
RETRY_DELAY_BUFFER_SECONDS = 2  # small safety margin added to the API's suggested delay
MIN_LINE_WORDS = 4  # a beat whose budget is below this gets no line (3-word lines come out clipped)

_RETRY_DELAY_RE = re.compile(r"retry[_ ]?delay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)", re.IGNORECASE)
_RETRY_IN_RE = re.compile(r"retry in ([\d.]+)s", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"retry after (\d+(?:\.\d+)?) seconds?", re.IGNORECASE)

_MOCK_PHRASES = [
    "A man walks toward the window",
    "The scene shifts to a busy street",
    "Two people sit at a table",
    "A car pulls up outside",
    "The camera pans across the hills",
    "A woman turns sharply",
    "A figure steps closer",
    "He steps back",
    "Lights flicker overhead",
    "The door creaks slowly open",
]
_mock_cycle = itertools.cycle(_MOCK_PHRASES)
_MOCK_STYLES = itertools.cycle(["narration-professional", "whispering", "narration-professional", "sad"])

# Stable behavioral rules — how the model should describe, regardless of any
# one call's frames or budget. Kept separate from the per-call user prompt so
# style/scope rules apply consistently rather than being re-argued each time.
_SYSTEM_PROMPT = (
    "You write audio-description narration for blind and low-vision viewers "
    "of a video. Your lines are performed by an expressive human-sounding "
    "narrator who takes the emotion from the words, so write the way a good "
    "storyteller speaks: flowing, present tense, concrete, with natural "
    "connectors ('as', 'then', 'when') rather than a telegraphic list. Let the "
    "mood live in word choice and rhythm: short, clipped sentences for tension, "
    "longer ones for calm. Write complete sentences with plain punctuation: "
    "no semicolons, no exclamation marks, no ellipses for effect, no "
    "quotation marks.\n\n"
    "Each request covers one stretch of the video with no dialogue, split into "
    "numbered scenes in time order. For every scene you get its frames and a "
    "word budget. Write one line per scene. A line is spoken at the moment its "
    "scene begins, so it must describe ONLY what that scene's frames show: "
    "never mention something that only appears in a later scene, and never "
    "re-describe an earlier one. Stay at or under each scene's word budget; "
    "shorter is better than padded. If a scene adds nothing new worth saying "
    "(the same shot continues, or its budget is tiny), return an empty "
    "narration for it so the soundtrack can breathe.\n\n"
    "Stay strictly accurate: describe only what is visibly shown. You may name "
    "mood the image supports (lighting, posture, a clearly visible expression), "
    "but never invent emotions, thoughts, dialogue, names, or plot. Read "
    "on-screen text aloud only when it matters to the story.\n\n"
    "A scene's frames run in time order, and its most important moment may be "
    "in a later frame (someone arriving, an attack, a reveal). Say what matters "
    "most to the story across the scene, not just the first static detail. "
    "Never describe an action that happens between frames unless the frames "
    "clearly show it (two people near each other is not a fight). When only "
    "hands, a back or a silhouette is visible, describe exactly that ('gloved "
    "hands') instead of guessing who it is. Mention skin colour or ethnicity "
    "only if you do so for every main character; otherwise leave it out.\n\n"
    "A request may include Context: the narration already spoken earlier in "
    "this video. Continue the story from there, and stay consistent about "
    "who's who: if someone was introduced as 'a young woman', keep calling her "
    "that rather than switching to 'the girl'. Only introduce a new identity "
    "if the frames clearly show someone new.\n\n"
    "Every scene starts at a cut, and the listener cannot see what changed. "
    "So begin each line with a noun that names its subject ('The soldier', "
    "'A robot', 'Gloved hands'), never with he, she, they, her or his: a "
    "pronoun after a cut points at the wrong person. Give a person a "
    "description from the Story guide or Context only when this scene's frames "
    "show what sets them apart (the eye device, the glasses); otherwise "
    "describe what you can see.\n\n"
    "A request may include a Story guide, written by someone who watched the "
    "whole video: the people seen so far, what has happened so far, and the "
    "dialogue spoken just before this stretch. Use it to recognize people "
    "(and call someone by name once the guide gives the name), to follow the "
    "plot, and to avoid repeating what was just said aloud. It never replaces "
    "the frames: each line still describes only what its own scene shows, and "
    "you never mention anything the guide doesn't say has happened yet.\n\n"
    "A request may also include reference frames from just before or after "
    "this stretch, labeled as reference-only. Use them only to recognize a "
    "recurring person or object across a cut (for example, whose hand is in "
    "frame). Never narrate anything that appears only in a reference frame.\n\n"
    "For each line also choose one delivery style from exactly this list: "
    + ", ".join(ARIA_STYLES) + ". Use 'narration-professional' unless the "
    "scene clearly calls for something else."
)

# Structured output for the Responses API: one entry per scene, each with a
# style the AriaNeural voice can perform. Strict mode needs every field required.
_NARRATION_FORMAT = {
    "type": "json_schema",
    "name": "audio_description",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "scene": {"type": "integer"},
                        "style": {"type": "string", "enum": list(ARIA_STYLES)},
                        "narration": {"type": "string"},
                    },
                    "required": ["scene", "style", "narration"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["lines"],
        "additionalProperties": False,
    },
}

# For providers without a schema parameter (Gemini), the same shape in words.
_JSON_INSTRUCTION = (
    'Respond with ONLY compact JSON, no markdown fences: {"lines": [{"scene": <number>, '
    '"style": "<one from the list>", "narration": "<the line, or empty>"}, ...]} '
    "with exactly one entry per scene."
)


def beat_budget(beat):
    """Words the line for this beat may use (0 means: no line)."""
    duration = beat["end"] - beat["start"]
    budget = word_budget(duration, config.NARRATION_DENSITY)
    if duration * config.NARRATION_DENSITY < 1.0:
        return 0
    return budget if budget >= MIN_LINE_WORDS else 0


def describe_window(beats, context=None, context_frame_paths=None, guide=None):
    """Return one (narration_text, delivery_style) per beat, in order.
    The text is "" for a beat that should stay silent.

    beats: [{"start", "end", "frames": [path, ...]}, ...] from timing.
    context: narration already spoken earlier in the video.
    context_frame_paths: frames from just before/after this window, passed as
        reference-only images so the model can recognize someone across a cut.
    guide: the story guide for this stretch, from the Understand stage
        (people, events and dialogue up to this point; never later ones).
    """
    budgets = [beat_budget(b) for b in beats]
    if not any(budgets):
        return [("", DEFAULT_NARRATION_STYLE) for _ in beats]
    if config.USE_MOCK:
        lines = _describe_mock(beats, budgets)
    elif config.DESCRIBE_PROVIDER == "gemini":
        lines = _describe_gemini(beats, budgets, context, context_frame_paths, guide)
    else:
        lines = _describe_real(beats, budgets, context, context_frame_paths, guide)
    # A beat with no budget never speaks, whatever the model wrote for it.
    return [line if budget else ("", line[1]) for line, budget in zip(lines, budgets)]


def _request_parts(beats, budgets, context, context_frame_paths, guide=None):
    """The user message as an ordered list of ("text", str) / ("image", path)."""
    total = sum(budgets)
    intro = (
        f"This stretch has {len(beats)} scene(s) and about {total} words of narration time in all. "
        "Write one line per scene, each within its own budget."
    )
    if guide:
        intro += f"\nStory guide:\n{guide}"
    if context:
        intro += f"\nContext: {context}"
    parts = [("text", intro)]
    if context_frame_paths:
        parts.append(("text", "Reference frames (identity only, do not narrate):"))
        parts.extend(("image", p) for p in context_frame_paths)
    for n, (beat, budget) in enumerate(zip(beats, budgets), start=1):
        seconds = beat["end"] - beat["start"]
        if budget:
            label = f"Scene {n}: {seconds:.1f}s, at most {budget} words."
        else:
            label = f"Scene {n}: {seconds:.1f}s, too short to narrate; return an empty line for it."
        parts.append(("text", label))
        parts.extend(("image", p) for p in beat["frames"])
    return parts


def _parse_lines(raw_text, count):
    """Parse {"lines": [...]} into exactly `count` (text, style) pairs, tolerating
    code fences and missing or out-of-range scene numbers. A reply that isn't
    valid JSON becomes the first beat's line rather than crashing the run."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()

    result = [("", DEFAULT_NARRATION_STYLE)] * count
    try:
        data = json.loads(text)
        entries = data.get("lines", []) if isinstance(data, dict) else data
        for position, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            try:
                index = int(entry.get("scene", position + 1)) - 1
            except (TypeError, ValueError):
                index = position
            if not 0 <= index < count:
                continue
            narration = " ".join(str(entry.get("narration", "")).split())
            style = str(entry.get("style", "")).strip().lower()
            result[index] = (narration, style if style in ARIA_STYLES else DEFAULT_NARRATION_STYLE)
        return result
    except (json.JSONDecodeError, AttributeError, TypeError):
        if text and count:
            result[0] = (text, DEFAULT_NARRATION_STYLE)
        return result


def _with_rate_limit_retry(call_fn):
    """Call call_fn(), retrying on rate-limit errors from either provider.
    Honors the API's own suggested retry delay when present in the error,
    falling back to a fixed delay otherwise. Re-raises any non-rate-limit
    error immediately, and re-raises the last error if retries run out."""
    last_exc = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return call_fn()
        except Exception as exc:
            if not _is_rate_limit_error(exc):
                raise
            last_exc = exc
            delay = _extract_retry_delay(exc)
            print(
                f"      rate limited, waiting {delay:.0f}s before retry "
                f"({attempt}/{MAX_RETRIES})..."
            )
            time.sleep(delay)
    raise last_exc


def _is_rate_limit_error(exc):
    text = f"{type(exc).__name__} {exc}"
    return "429" in text or "RESOURCE_EXHAUSTED" in text or "RateLimitError" in text


def _extract_retry_delay(exc):
    text = str(exc)
    for pattern in (_RETRY_DELAY_RE, _RETRY_IN_RE, _RETRY_AFTER_RE):
        match = pattern.search(text)
        if match:
            return float(match.group(1)) + RETRY_DELAY_BUFFER_SECONDS
    return DEFAULT_RETRY_DELAY_SECONDS



def _image_data_url(frame_path):
    with open(frame_path, "rb") as f:
        image_b64 = base64.b64encode(f.read()).decode("utf-8")
    return f"data:image/jpeg;base64,{image_b64}"


_azure_client = None


def _get_azure_client():
    """OpenAI client for the Azure OpenAI v1 endpoint. Signs in with Entra ID
    (the web app's managed identity on Azure, `az login` locally) unless
    AZURE_OPENAI_KEY is set."""
    global _azure_client
    if _azure_client is None:
        from openai import OpenAI

        if not config.AZURE_OPENAI_ENDPOINT or not config.AZURE_OPENAI_DEPLOYMENT:
            raise RuntimeError("Set AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_DEPLOYMENT (or USE_MOCK=true)")
        if config.AZURE_OPENAI_KEY:
            api_key = config.AZURE_OPENAI_KEY
        else:
            from azure.identity import DefaultAzureCredential, get_bearer_token_provider

            api_key = get_bearer_token_provider(
                DefaultAzureCredential(exclude_interactive_browser_credential=True),
                config.AZURE_OPENAI_TOKEN_SCOPE,
            )
        _azure_client = OpenAI(
            base_url=config.AZURE_OPENAI_ENDPOINT.rstrip("/") + "/openai/v1/",
            api_key=api_key,
            timeout=180,
            max_retries=2,  # the SDK honors Retry-After on 429/5xx; _with_rate_limit_retry adds more
        )
    return _azure_client



def _describe_mock(beats, budgets):
    lines = []
    for budget in budgets:
        if not budget:
            lines.append(("", DEFAULT_NARRATION_STYLE))
            continue
        for _ in range(len(_MOCK_PHRASES)):
            phrase = next(_mock_cycle)
            if len(phrase.split()) <= budget:
                break
        else:
            phrase = "He steps back"
        lines.append((phrase + ".", next(_MOCK_STYLES)))
    return lines


def _describe_real(beats, budgets, context=None, context_frame_paths=None, guide=None):
    """Azure OpenAI GPT-5.6 through the Responses API, with a strict JSON schema."""
    client = _get_azure_client()
    detail = config.AZURE_OPENAI_IMAGE_DETAIL

    content = []
    for kind, value in _request_parts(beats, budgets, context, context_frame_paths, guide):
        if kind == "text":
            content.append({"type": "input_text", "text": value})
        else:
            content.append({"type": "input_image", "image_url": _image_data_url(value), "detail": detail})

    response = _with_rate_limit_retry(
        lambda: client.responses.create(
            model=config.AZURE_OPENAI_DEPLOYMENT,
            instructions=_SYSTEM_PROMPT,
            input=[{"role": "user", "content": content}],
            reasoning={"effort": config.AZURE_OPENAI_REASONING_EFFORT},
            text={"format": _NARRATION_FORMAT, "verbosity": "low"},
            max_output_tokens=config.AZURE_OPENAI_MAX_OUTPUT_TOKENS,
            store=False,
        )
    )
    text = (response.output_text or "").strip()
    if not text:
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None) or response.status
        raise RuntimeError(
            f"Azure OpenAI returned no narration ({reason}). If this is max_output_tokens, "
            f"raise AZURE_OPENAI_MAX_OUTPUT_TOKENS or lower AZURE_OPENAI_REASONING_EFFORT."
        )
    return _parse_lines(text, len(beats))


def _describe_gemini(beats, budgets, context=None, context_frame_paths=None, guide=None):
    """Gemini fallback for local testing (DESCRIBE_PROVIDER=gemini).
    Same prompts, same budget logic, different provider."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=config.GEMINI_API_KEY)

    def image_part(frame_path):
        with open(frame_path, "rb") as f:
            return types.Part.from_bytes(data=f.read(), mime_type="image/jpeg")

    parts = [
        value if kind == "text" else image_part(value)
        for kind, value in _request_parts(beats, budgets, context, context_frame_paths, guide)
    ]
    gemini_config = types.GenerateContentConfig(
        system_instruction=_SYSTEM_PROMPT + "\n\n" + _JSON_INSTRUCTION,
        response_mime_type="application/json",
    )
    response = _with_rate_limit_retry(
        lambda: client.models.generate_content(
            model="gemini-flash-latest", contents=parts, config=gemini_config
        )
    )
    return _parse_lines(response.text, len(beats))
