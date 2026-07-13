"""
TEMPLATE — copy this file to add a new capability to the assistant.

To add a tool:
  1. Copy this file to  tools/<your_tool>.py
  2. Fill in TOOL (name, description, input_schema) and the run(args) function
  3. Restart the app — it auto-discovers every tools/*.py (files starting with "_" are ignored)

The `description` is how Claude decides WHEN to use your tool, so make it specific.
`run(args)` receives the validated input dict and returns any JSON-serializable result.
Keep each tool's data under ../data/ so the project stays self-contained.
"""

TOOL = {
    "name": "example_tool",
    "description": "What this tool does and WHEN Claude should reach for it. Be specific.",
    "input_schema": {
        "type": "object",
        "properties": {
            "some_arg": {"type": "string", "description": "what it is / how to fill it"},
        },
        "required": ["some_arg"],
    },
}


def run(args):
    # Do the work: query a sqlite db in ../data, read a file, call an API, etc.
    return {"result": f"you passed: {args.get('some_arg')}"}
