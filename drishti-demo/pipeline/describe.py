"""Stage 3: describe a silent window's sequence of frames for a blind viewer.

USE_MOCK selects between a real vision-model call and a mock that returns
canned short phrases. When real, config.DESCRIBE_PROVIDER picks Azure OpenAI
(GPT-5 vision, the spec'd production path) or Gemini (a temporary stand-in
while Azure OpenAI quota is being sorted out). All paths share the same
signature and return type so downstream stages never branch on any of this.

A slot may span several scene changes within one silent stretch, so
describe_scene_sequence() takes all of that stretch's frames at once and
budgets the response to the time actually available for narration.
"""

import base64
import itertools

import config
from pipeline.util import word_budget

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

# Stable behavioral rules — how the model should describe, regardless of any
# one call's frames or budget. Kept separate from the per-call user prompt so
# style/scope rules apply consistently rather than being re-argued each time.
_SYSTEM_PROMPT = (
    "You write audio-description narration for blind and low-vision viewers "
    "of a video. Each request shows you consecutive key frames from one "
    "continuous silent stretch of the video (no dialogue is playing during "
    "that stretch). Describe what happens across the frames as a sequence "
    "of short, present-tense phrases — telegraphic style, not full "
    "sentences. Focus only on visually salient actions, movement, and scene "
    "changes; ignore incidental background detail that doesn't aid "
    "understanding. You may name a facial expression or body-language cue "
    "(e.g. 'glares angrily', 'smiles') if it is clearly visible, but never "
    "invent emotions, thoughts, dialogue, or context that isn't visibly "
    "shown. Each request tells you exactly how many words you have "
    "available for that sequence — stay at or under that budget."
)

# Per-call specifics — what varies from one slot to the next.
_USER_PROMPT_TEMPLATE = "You have about {budget} words of narration time for this sequence."


def describe_scene_sequence(frame_paths, max_duration, context=None):
    """Return a short, budget-aware narration covering frame_paths."""
    if config.USE_MOCK:
        return _describe_mock(frame_paths, max_duration, context)
    if config.DESCRIBE_PROVIDER == "gemini":
        return _describe_gemini(frame_paths, max_duration, context)
    return _describe_real(frame_paths, max_duration, context)


def _describe_mock(frame_paths, max_duration, context=None):
    budget = word_budget(max_duration)
    n_phrases = max(1, min(len(frame_paths), budget // 3, 4))
    phrases = [next(_mock_cycle) for _ in range(n_phrases)]
    return ". ".join(phrases) + "."


def _describe_real(frame_paths, max_duration, context=None):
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
    for frame_path in frame_paths:
        with open(frame_path, "rb") as f:
            image_b64 = base64.b64encode(f.read()).decode("utf-8")
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}}
        )

    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]

    response = client.chat.completions.create(
        model=config.AZURE_OPENAI_DEPLOYMENT,
        messages=messages,
        max_completion_tokens=150,
    )
    return response.choices[0].message.content.strip()


def _describe_gemini(frame_paths, max_duration, context=None):
    """Temporary stand-in for _describe_real while Azure OpenAI quota is
    being sorted out. Same prompts, same budget logic, different provider."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=config.GEMINI_API_KEY)

    budget = word_budget(max_duration)
    prompt = _USER_PROMPT_TEMPLATE.format(budget=budget)
    if context:
        prompt += f"\nContext: {context}"

    parts = [prompt]
    for frame_path in frame_paths:
        with open(frame_path, "rb") as f:
            parts.append(types.Part.from_bytes(data=f.read(), mime_type="image/jpeg"))

    gemini_config = types.GenerateContentConfig(system_instruction=_SYSTEM_PROMPT)
    response = client.models.generate_content(
        model="gemini-flash-latest", contents=parts, config=gemini_config
    )
    return response.text.strip()
