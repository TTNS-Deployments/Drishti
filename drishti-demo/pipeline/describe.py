"""Stage 3: describe a silent window's sequence of frames for a blind viewer.

USE_MOCK selects between a real vision-model call and a mock that returns
canned short phrases. When real, config.DESCRIBE_PROVIDER picks Azure OpenAI
(GPT-5 vision, the spec'd production path) or Gemini (a temporary stand-in
while Azure OpenAI quota is being sorted out). All paths share the same
signature and return type so downstream stages never branch on any of this.

A slot may span several scene changes within one silent stretch, so
describe_scene_sequence() takes all of that stretch's frames at once and
budgets the response to the time actually available for narration. It
returns (narration_text, delivery_style) — the model picks a delivery style
from ARIA_STYLES matching the scene's mood (e.g. "whispering" for a tense
close-up, "narration-professional" as the neutral default), which
narrate.py uses to voice the line accordingly when the configured voice
supports it.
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

_RETRY_DELAY_RE = re.compile(r"retry[_ ]?delay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)", re.IGNORECASE)
_RETRY_IN_RE = re.compile(r"retry in ([\d.]+)s", re.IGNORECASE)

_MOCK_PHRASES = [
    "Man walks toward window",
    "Scene shifts to a street",
    "Two people sit at a table",
    "Car pulls up outside",
    "Camera pans across the landscape",
    "Woman turns sharply",
    "Figure steps closer",
    "Man steps back",
    "Lights flicker overhead",
    "Door creaks open slowly",
]
_mock_cycle = itertools.cycle(_MOCK_PHRASES)
_MOCK_STYLES = itertools.cycle(["narration-professional", "whispering", "terrified", "sad"])

# Stable behavioral rules — how the model should describe, regardless of any
# one call's frames or budget. Kept separate from the per-call user prompt so
# style/scope rules apply consistently rather than being re-argued each time.
_SYSTEM_PROMPT = (
    "You write audio-description narration for blind and low-vision viewers "
    "of a video, in a flowing, cinematic storytelling voice — not a flat "
    "list of facts. Each request shows you consecutive key frames from one "
    "continuous silent stretch of the video (no dialogue is playing during "
    "that stretch). Narrate what happens across the frames as connected, "
    "present-tense sentences that read like a story being told aloud, using "
    "natural connectors ('as', 'then', 'when') to link actions and build "
    'momentum — for example: "As she walks down the dimly lit street, she '
    'sees a man and stops." Do not write a telegraphic list of disconnected '
    'phrases like "Woman walks. Sees man. Stops."\n\n'
    "Stay strictly accurate: describe only what is visibly shown. You may "
    "lean into mood the scene visibly supports (lighting, empty space, a "
    "character's posture or expression) and name a facial expression or "
    "body-language cue if clearly visible (e.g. 'glares angrily', 'smiles'), "
    "but never invent emotions, thoughts, dialogue, or plot points that "
    "aren't visibly shown. Each request tells you exactly how many words "
    "you have available for that sequence — stay at or under that budget, "
    "choosing words that carry weight rather than padding.\n\n"
    "Each request may include Context: the narration already spoken earlier "
    "in this same video. Continue the story naturally from there, keeping "
    "the same tone, and stay consistent about who's who — if it already "
    "identified someone (e.g. 'a young woman'), keep referring to that same "
    "person the same way rather than switching to 'the girl' or an "
    "ambiguous 'she' that reads as a different person; only introduce a new "
    "identity if the frames clearly show someone new.\n\n"
    "Some requests also include a couple of reference frames from just "
    "before or after this segment, clearly labeled as reference-only. Use "
    "them purely to recognize a recurring person or object across a cut — "
    "for example, if this segment shows only a hand holding something, a "
    "reference frame showing that same person's face lets you say 'she "
    "holds...' instead of the vaguer 'a hand holds...'. Never narrate "
    "anything that happens only in a reference frame; they exist solely to "
    "identify continuity, not to add new events.\n\n"
    "Also choose ONE delivery style for the narrator, matching the mood of "
    "the scene, from exactly this list: " + ", ".join(ARIA_STYLES) + ". "
    "Use 'narration-professional' when nothing more specific fits.\n\n"
    "Respond with ONLY compact JSON on a single line, no markdown fences, "
    "no extra commentary: "
    '{"style": "<one from the list>", "narration": "<the narration text>"}'
)

# Per-call specifics — what varies from one slot to the next.
_USER_PROMPT_TEMPLATE = "You have about {budget} words of narration time for this sequence."


def describe_scene_sequence(frame_paths, max_duration, context=None, context_frame_paths=None):
    """Return (narration_text, delivery_style) for this window's frames.

    context_frame_paths: optional frames from just before/after this window,
    passed as reference-only images so the model can visually confirm a
    recurring person/object across a cut (e.g. whose hand is in frame) even
    when this window's own frames don't show enough to identify them.
    """
    if config.USE_MOCK:
        return _describe_mock(frame_paths, max_duration, context)
    if config.DESCRIBE_PROVIDER == "gemini":
        return _describe_gemini(frame_paths, max_duration, context, context_frame_paths)
    return _describe_real(frame_paths, max_duration, context, context_frame_paths)


def _parse_description_response(raw_text):
    """Parse the model's {"style", "narration"} JSON, tolerating markdown
    code fences and falling back to (raw text, default style) if the
    response isn't valid JSON — a malformed reply shouldn't crash the run."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()

    try:
        data = json.loads(text)
        narration = str(data.get("narration", "")).strip()
        style = str(data.get("style", "")).strip().lower()
        if narration:
            return narration, style if style in ARIA_STYLES else DEFAULT_NARRATION_STYLE
    except (json.JSONDecodeError, AttributeError):
        pass

    return text, DEFAULT_NARRATION_STYLE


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
    for pattern in (_RETRY_DELAY_RE, _RETRY_IN_RE):
        match = pattern.search(text)
        if match:
            return float(match.group(1)) + RETRY_DELAY_BUFFER_SECONDS
    return DEFAULT_RETRY_DELAY_SECONDS


def _describe_mock(frame_paths, max_duration, context=None):
    budget = word_budget(max_duration)
    n_phrases = max(1, min(len(frame_paths), budget // 3, 4))
    phrases = [next(_mock_cycle) for _ in range(n_phrases)]
    return ". ".join(phrases) + ".", next(_MOCK_STYLES)


def _image_content_block(frame_path):
    with open(frame_path, "rb") as f:
        image_b64 = base64.b64encode(f.read()).decode("utf-8")
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}}


def _describe_real(frame_paths, max_duration, context=None, context_frame_paths=None):
    # NOTE: api_version and the max_completion_tokens param name are our best
    # guess for a GPT-5 Azure deployment as of this writing — untestable until
    # real keys exist. Re-verify both against Azure's current docs then.
    from openai import AzureOpenAI

    client = AzureOpenAI(
        azure_endpoint=config.AZURE_OPENAI_ENDPOINT,
        api_key=config.AZURE_OPENAI_KEY,
        api_version="2024-12-01-preview",
    )

    budget = word_budget(max_duration)
    prompt = _USER_PROMPT_TEMPLATE.format(budget=budget)
    if context:
        prompt += f"\nContext: {context}"

    content = [{"type": "text", "text": prompt}]
    if context_frame_paths:
        content.append({"type": "text", "text": "Reference frames (identity only, do not narrate):"})
        content.extend(_image_content_block(p) for p in context_frame_paths)
        content.append({"type": "text", "text": "Frames to narrate:"})
    content.extend(_image_content_block(p) for p in frame_paths)

    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]

    response = _with_rate_limit_retry(
        lambda: client.chat.completions.create(
            model=config.AZURE_OPENAI_DEPLOYMENT,
            messages=messages,
            max_completion_tokens=150,
        )
    )
    return _parse_description_response(response.choices[0].message.content)


def _describe_gemini(frame_paths, max_duration, context=None, context_frame_paths=None):
    """Temporary stand-in for _describe_real while Azure OpenAI quota is
    being sorted out. Same prompts, same budget logic, different provider."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=config.GEMINI_API_KEY)

    def image_part(frame_path):
        with open(frame_path, "rb") as f:
            return types.Part.from_bytes(data=f.read(), mime_type="image/jpeg")

    budget = word_budget(max_duration)
    prompt = _USER_PROMPT_TEMPLATE.format(budget=budget)
    if context:
        prompt += f"\nContext: {context}"

    parts = [prompt]
    if context_frame_paths:
        parts.append("Reference frames (identity only, do not narrate):")
        parts.extend(image_part(p) for p in context_frame_paths)
        parts.append("Frames to narrate:")
    parts.extend(image_part(p) for p in frame_paths)

    gemini_config = types.GenerateContentConfig(system_instruction=_SYSTEM_PROMPT)
    response = _with_rate_limit_retry(
        lambda: client.models.generate_content(
            model="gemini-flash-latest", contents=parts, config=gemini_config
        )
    )
    return _parse_description_response(response.text)
