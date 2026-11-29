from google.genai import types

from gemini_client import generate_text

def run_developer_agent(blueprint_json_str: str, api_key: str | None = None) -> str:
    system_instruction = (
        "You are an expert Unity C# gameplay programmer. "
        "Return ONLY one fenced C# code block and nothing outside the code block. "
        "The code must be immediately usable in Unity."
    )
    prompt = (
        "Convert this JSON blueprint into a complete Unity C# finite state machine controller.\n"
        "Hard requirements:\n"
        "- Include using UnityEngine;\n"
        "- Declare one public class whose name is derived from npc_profile.system_name and inherits MonoBehaviour.\n"
        "- Use an enum-based state machine for NPC states.\n"
        "- Include public void StartDialogue().\n"
        "- Include public void ChooseOption(int index).\n"
        "- Include a CheckCondition(...) method, or an equivalent condition-checking function with a clear name.\n"
        "- Store dialogue nodes and options in serializable C# data structures.\n"
        "- Implement state transitions from option next_node_id values.\n"
        "- Do not include TODO, placeholder text, ellipses, pseudocode, markdown explanations, or comments that describe missing work.\n"
        "- Do not write any prose outside the code block.\n\n"
        f"JSON blueprint:\n{blueprint_json_str}"
    )
    
    return generate_text(
        prompt,
        types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.1,
        ),
        api_key=api_key,
    )
