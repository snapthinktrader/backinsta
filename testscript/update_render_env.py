"""
Script to update environment variables on Render service and optionally trigger a deploy.
"""

import argparse
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

DEFAULT_SERVICE_ID = "srv-dbfblla9lscs739gtf10"
CONFIG_FILE = Path.home() / ".render" / "profiles" / "backinsta.yaml"

MANAGED_ENV_DEFAULTS: dict[str, str | None] = {
    "ALLOW_IMAGE_FALLBACK": "false",
    "REEL_POLL_TIMEOUT_SECONDS": None,
    "REEL_MAX_RETRIES": None,
    "REEL_STALE_PROCESSING_MINUTES": None,
    "USE_INSTAGRAM_REELS": None,
    "USE_YOUTUBE_SHORTS": None,
    "USE_VOICE_NARRATION": None,
    "USE_FACEBOOK_PAGE": None,
    "FB_PAGE_ID": None,
    "FB_PAGE_ACCESS_TOKEN": None,
    "REACT_APP_ACCESS_TOKEN": None,
    "REACT_APP_INSTAGRAM_BUSINESS_ACCOUNT_ID": None,
    "GROQ_MODEL": None,
    "GROQ_API_KEY": None,
    "GROQ_API_KEYS": None,
}


def get_service_id() -> str:
    service_id = os.getenv("RENDER_SERVICE_ID", DEFAULT_SERVICE_ID).strip()
    return service_id or DEFAULT_SERVICE_ID


def get_api_key(config_file: Path = CONFIG_FILE) -> str:
    env_key = os.getenv("RENDER_API_KEY", "").strip()
    if env_key:
        return env_key

    if not config_file.exists():
        raise FileNotFoundError(f"RENDER_API_KEY not set and missing {config_file}")

    in_api_block = False
    fallback_key: str | None = None

    with config_file.open(encoding="utf-8") as f:
        for raw_line in f:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw_line) - len(raw_line.lstrip(" "))
            if indent == 0:
                in_api_block = stripped == "api:"
                continue
            if stripped.startswith("key:"):
                val = stripped.split(":", 1)[1].strip().strip("\"'")
                if val:
                    if in_api_block:
                        return val
                    if fallback_key is None:
                        fallback_key = val

    if fallback_key:
        return fallback_key
    raise ValueError(f"API key not found in RENDER_API_KEY or {config_file}")


def build_updates() -> dict[str, str]:
    updates: dict[str, str] = {}
    for key, explicit_default in MANAGED_ENV_DEFAULTS.items():
        local_val = os.getenv(key)
        if local_val is not None and local_val.strip() != "":
            updates[key] = local_val.strip()
        elif explicit_default is not None and explicit_default != "":
            updates[key] = explicit_default
    return updates


def trigger_deploy(service_id: str, headers: dict[str, str]) -> bool:
    print(f"\n🚀 Triggering deploy for Render service {service_id}...")
    deploy_res = requests.post(
        f"https://api.render.com/v1/services/{service_id}/deploys",
        headers=headers,
        json={},
    )
    if deploy_res.status_code in (200, 201, 202):
        data = deploy_res.json() if deploy_res.content else {}
        deploy_id = data.get("id") or data.get("deploy", {}).get("id", "unknown")
        print(f"✅ Deploy triggered successfully (deploy id: {deploy_id})")
        return True
    print(f"❌ Failed to trigger deploy: {deploy_res.status_code} - {deploy_res.text}")
    return False


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync non-empty local environment variables to a Render service."
    )
    parser.add_argument(
        "--deploy",
        action="store_true",
        help="Trigger a Render deploy after updating environment variables.",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    load_dotenv()

    service_id = get_service_id()
    api_key = get_api_key()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    print(f"📡 Fetching existing env-vars for {service_id}...")
    res = requests.get(
        f"https://api.render.com/v1/services/{service_id}/env-vars",
        headers=headers,
    )
    if res.status_code != 200:
        print(f"❌ Failed to fetch env vars: {res.status_code} - {res.text}")
        return 1

    existing_vars = res.json()
    env_dict = {item["envVar"]["key"]: item["envVar"]["value"] for item in existing_vars}
    print(f"Found {len(env_dict)} existing environment variables.")

    updates = build_updates()
    env_dict.update(updates)

    payload = [{"key": k, "value": v} for k, v in env_dict.items()]

    print(f"\n📤 Updating {len(payload)} environment variables on Render ({len(updates)} managed)...")
    put_res = requests.put(
        f"https://api.render.com/v1/services/{service_id}/env-vars",
        headers=headers,
        json=payload,
    )

    if put_res.status_code != 200:
        print(f"❌ Failed to update env vars: {put_res.status_code} - {put_res.text}")
        return 1

    print("✅ Environment variables updated successfully on Render!")
    for k in updates:
        print(f"   - {k} synced")

    if args.deploy and not trigger_deploy(service_id, headers):
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
