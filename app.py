"""Web server: chat UI + /ask JSON endpoint.

The SAME brain (agent.answer) sits behind every front-end — the web page here, an iOS
Shortcut/widget, Siri, etc. They all just POST {"question": "..."} to /ask.
"""
import os
from flask import Flask, request, jsonify, send_from_directory
from agent import answer

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")

app = Flask(__name__, static_folder=WEB, static_url_path="")

# friendly name -> model id (the UI sends "sonnet"/"opus"/"haiku")
MODELS = {
    "sonnet": "claude-sonnet-4-6",
    "opus": "claude-opus-4-8",
    "haiku": "claude-haiku-4-5-20251001",
}
# ($/input token, $/output token)
PRICES = {
    "claude-sonnet-4-6": (3e-6, 15e-6),
    "claude-opus-4-8": (15e-6, 75e-6),
    "claude-haiku-4-5-20251001": (1e-6, 5e-6),
}


@app.get("/")
def index():
    return send_from_directory(WEB, "index.html")


@app.post("/ask")
def ask():
    data = request.get_json(silent=True) or {}
    q = (data.get("question") or "").strip()
    if not q:
        return jsonify({"error": "no question"}), 400
    # sanitize client-supplied conversation history: keep clean user/assistant text turns
    history = []
    for m in (data.get("history") or [])[-20:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            history.append({"role": m["role"], "content": m["content"]})
    model = MODELS.get((data.get("model") or "").lower())  # unknown/empty -> agent default (Sonnet)
    try:
        text, usage = answer(q, history=history, model=model)
        pin, pout = PRICES.get(usage.get("model"), (3e-6, 15e-6))
        cost = usage["input"] * pin + usage["output"] * pout
        return jsonify({
            "answer": text,
            "tokens": usage["input"] + usage["output"],
            "cost": round(cost, 4),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", 8765)))
