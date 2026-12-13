#!/usr/bin/env python3
"""Print a Prism streaming response progressively for the demo video."""

import argparse
import json
import urllib.error
import urllib.request


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:18081")
    parser.add_argument("--key", required=True)
    parser.add_argument("--model", default="fast")
    parser.add_argument("--prompt", default="Explain server-sent events simply.")
    args = parser.parse_args()

    payload = {
        "model": args.model,
        "stream": True,
        "messages": [{"role": "user", "content": args.prompt}],
    }
    request = urllib.request.Request(
        args.url.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {args.key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            print(f"HTTP {response.status}")
            print(f"Provider: {response.headers.get('x-prism-provider')}")
            print(f"Cache: {response.headers.get('x-prism-cache')}")
            print("--- streaming ---")
            for line in response:
                print(line.decode("utf-8", errors="replace"), end="", flush=True)
            print("\n--- stream complete ---")
    except urllib.error.HTTPError as error:
        print(error.read().decode("utf-8", errors="replace"))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
