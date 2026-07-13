"""Generic tool-using agent. Auto-discovers tools/ and routes questions to Claude.

This file never needs to change when you add features — new capabilities are just
new files in tools/. The agent loads whatever tools exist, hands them to Claude, and
lets Claude decide which to call for a given question.
"""
import os
import json
import datetime
import importlib
import pkgutil

from dotenv import load_dotenv
import anthropic

import tools as tools_pkg

load_dotenv(os.path.join(os.path.dirname(__file__), "config", ".env"))
MODEL = os.environ.get("MODEL", "claude-sonnet-4-6")

SYSTEM = (
    "You are Eric's personal life assistant. Answer questions about his life by using the available "
    "tools to search his personal data (texts, location history, and whatever else is wired in). Be "
    "concise and direct, and back answers with specifics — dates, names, short quotes — drawn from the data.\n\n"
    "SEARCHING TEXTS — be persistent and resourceful:\n"
    "- All words in one query must appear in the SAME message, so use FEW, distinctive keywords (1-2). Fewer terms = broader results.\n"
    "- If a search returns nothing, DO NOT give up. Broaden it: drop words, and try synonyms, nicknames, place variants and abbreviations (e.g. 'WA' vs 'Washington', a city instead of the state).\n"
    "- An event or person is often mentioned by someone OTHER than the subject — also search likely people via the contact filter, not just the obvious name.\n"
    "- To find a SPECIFIC like an address or phone number, don't search the literal word 'address' — it won't be there. Instead search that person's thread for distinctive tokens (a city, a street word like 'St'/'Ave', a ZIP), or pull up their messages directly (search_texts with a contact and no query) and scan them. If the user names a place (e.g. a city), search the contact together with that place.\n"
    "- Run several searches from different angles before concluding the information isn't there.\n\n"
    "This is an ongoing conversation — use the earlier turns for context. When the user follows up with 'it', 'that', 'she', 'are you sure', etc., resolve the reference from the prior messages and act on it; never claim the conversation just started.\n\n"
    "LOCATION / 'where was I' questions — triangulate from ALL sources, don't stop at the first hit:\n"
    "- Call where_was_i (Google Timeline covers May 2025 onward; geotagged photos cover ~Oct 2017 onward).\n"
    "- ALSO search the texts for location clues around that date — place names, and phrases like 'just got to <place>', 'in <city>', 'heading to', 'made it to', or travel/check-in messages. This is ESSENTIAL for dates before May 2025 (no Timeline) and any time the photo data is sparse or empty.\n"
    "- Combine everything into one best answer, and say which sources you used and how confident you are.\n\n"
    "Use multiple tools when useful. Only after genuinely trying several angles should you say something isn't found — and say so honestly rather than guessing. Today's date is {today}."
)


def load_tools():
    """Discover every tools/*.py module that defines TOOL + run()."""
    registry = {}
    for m in pkgutil.iter_modules([os.path.dirname(tools_pkg.__file__)]):
        if m.name.startswith("_"):
            continue
        mod = importlib.import_module(f"tools.{m.name}")
        if hasattr(mod, "TOOL") and hasattr(mod, "run"):
            registry[mod.TOOL["name"]] = (mod.TOOL, mod.run)
    return registry


def answer(question, history=None, max_turns=8, model=None):
    registry = load_tools()
    tool_defs = [t for (t, _) in registry.values()]
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from env/.env
    use_model = model or MODEL
    system = SYSTEM.format(today=datetime.date.today().isoformat())
    messages = list(history or []) + [{"role": "user", "content": question}]
    usage = {"input": 0, "output": 0, "model": use_model}

    for _ in range(max_turns):
        resp = client.messages.create(
            model=use_model, max_tokens=1500, system=system, tools=tool_defs, messages=messages
        )
        usage["input"] += resp.usage.input_tokens
        usage["output"] += resp.usage.output_tokens
        if resp.stop_reason != "tool_use":
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            return text, usage

        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for block in resp.content:
            if block.type == "tool_use":
                tool = registry.get(block.name)
                try:
                    out = tool[1](block.input) if tool else {"error": f"unknown tool {block.name}"}
                except Exception as e:
                    out = {"error": str(e)}
                results.append(
                    {"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(out)[:12000]}
                )
        messages.append({"role": "user", "content": results})

    return "(stopped after too many tool calls)", usage


if __name__ == "__main__":
    import sys
    text, usage = answer(" ".join(sys.argv[1:]) or "what can you do?")
    print(text)
    print("usage:", usage)
