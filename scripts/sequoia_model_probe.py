#!/usr/bin/env python3
"""Exercise the configured DSA model without market data, reports or notifications."""
from pathlib import Path
import logging
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    from src.analyzer import GeminiAnalyzer

    logging.basicConfig(level=logging.INFO)
    outcome = {"success": False, "checks": []}
    try:
        analyzer = GeminiAnalyzer()
        for stream in (False, True):
            text, model, _ = analyzer._call_litellm(
                "Respond with exactly OK. Do not include any other text.",
                {"max_tokens": 512, "temperature": 0.0, "timeout": 60},
                stream=stream,
            )
            if text.strip().upper().rstrip(".") != "OK":
                raise RuntimeError("Model probe did not return the expected answer")
            print(f"Model probe passed: requested_stream={stream}, model={model}")
            outcome["checks"].append({"requested_stream": stream, "model": model, "ok": True})
        outcome["success"] = True
    except Exception as exc:
        # The analyzer logs sanitized diagnostics; do not dump raw provider payloads.
        outcome["error_type"] = type(exc).__name__
        print(f"Model probe failed: {type(exc).__name__}", file=sys.stderr)
    Path("reports").mkdir(exist_ok=True)
    Path("reports/model_probe.json").write_text(json.dumps(outcome, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0 if outcome["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
