"""Local chat in the terminal, same pipeline as WhatsApp but no Meta involved.

    python -m app.chat                  # interactive
    python -m app.chat --reset          # forget earlier CLI history first
    echo "Bei ya chai?" | python -m app.chat
"""

import argparse
import logging
import sys

from app.config import get_settings
from app.main import build_assistant


def main() -> None:
    parser = argparse.ArgumentParser(description="Chat with the assistant locally.")
    parser.add_argument("--phone", default="cli-local", help="conversation id to use (default: cli-local)")
    parser.add_argument("--reset", action="store_true", help="clear this conversation's history first")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)
    settings = get_settings()
    if not settings.anthropic_api_key:
        sys.exit("ANTHROPIC_API_KEY is empty. Copy .env.example to .env and set it.")

    assistant = build_assistant(settings)
    if args.reset:
        assistant.store.clear_history(args.phone)

    interactive = sys.stdin.isatty()
    print(f"Chatting with the {assistant.business.name} assistant ({settings.llm_model}). Ctrl+D to quit.\n")
    while True:
        try:
            text = input("You: " if interactive else "")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not text.strip():
            continue
        if not interactive:
            print(f"You: {text}")
        print(f"Assistant: {assistant.reply(args.phone, text)}\n")


if __name__ == "__main__":
    main()
