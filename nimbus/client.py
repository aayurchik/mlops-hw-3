import argparse
import json
import os
from uuid import uuid5, NAMESPACE_URL
from urllib.parse import quote

import httpx
from dotenv import load_dotenv

load_dotenv()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", default="alice", choices=["alice", "anton", "olga", "boris"])
    commands = parser.add_subparsers(dest="command", required=True)

    chat = commands.add_parser("chat")
    chat.add_argument("session")
    chat.add_argument("text")

    remember = commands.add_parser("remember")
    remember.add_argument("key_or_fact")
    remember.add_argument("fact", nargs="?")

    commands.add_parser("memories")

    forget = commands.add_parser("forget")
    forget.add_argument("memory_id")

    forget_key = commands.add_parser("forget-key")
    forget_key.add_argument("memory_key")

    for name in ("confirm", "deny"):
        command = commands.add_parser(name)
        command.add_argument("session")
        command.add_argument("proposal_id")

    args = parser.parse_args()
    token = os.environ[f"TOKEN_{args.user.upper()}"]
    base_url = os.getenv("AGENT_BASE_URL", "http://127.0.0.1:8000")

    with httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=90) as client:
        if hasattr(args, "session"):
            dialog_id = str(uuid5(NAMESPACE_URL, f"nimbus:{args.user}:{args.session}"))

        if args.command == "chat":
            with client.stream("POST", "/chat", json={"dialog_id": dialog_id, "text": args.text}) as response:
                response.raise_for_status()
                event = None
                for line in response.iter_lines():
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                        if event == "text":
                            print(data["text"], end="", flush=True)
                        else:
                            print(f"\n[{event}] {json.dumps(data, ensure_ascii=False)}")
            return

        if args.command == "remember":
            payload = {"fact": args.key_or_fact} if args.fact is None else {"memory_key": args.key_or_fact, "fact": args.fact}
            response = client.post("/memories", json=payload)
        elif args.command == "memories":
            response = client.get("/memories")
        elif args.command == "forget":
            response = client.delete(f"/memories/{args.memory_id}")
        elif args.command == "forget-key":
            response = client.delete(f"/memories/by-key/{quote(args.memory_key, safe='')}")
        else:
            response = client.post(f"/dialogs/{dialog_id}/proposals/{args.proposal_id}/{args.command}")

        response.raise_for_status()
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()