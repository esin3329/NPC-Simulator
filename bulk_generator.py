import json

from google.genai import types

from gemini_client import generate_text

def run_bulk_generator(blueprint_json_str: str, count: int = 5, api_key: str | None = None) -> list | str:
    system_instruction = "You are an Efficient Game Content Copywriter. Output natural Korean dialogues as a JSON list."
    prompt = f"Generate {count} additional ambient/daily dialogues for this blueprint:\n{blueprint_json_str}"
    
    text = generate_text(
        prompt,
        types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            temperature=0.7,
        ),
        api_key=api_key,
    )
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text

    return parsed if isinstance(parsed, list) else text
