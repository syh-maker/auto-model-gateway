from __future__ import annotations

import argparse
import getpass
from pathlib import Path
from urllib.parse import urlparse

import yaml


ENV_KEYS = (
    "PRIMARY_API_KEY",
    "PRIMARY_API_KEY_2",
    "PRIMARY_API_KEY_3",
    "SECONDARY_API_KEY",
    "SECONDARY_API_KEY_2",
    "SECONDARY_API_KEY_3",
)


def _valid_url(value: str) -> str:
    value = value.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid API base URL: {value!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("API base URL must not contain credentials, query parameters, or fragments")
    return value


def _clean_secret(value: str) -> str:
    value = value.strip()
    if any(char in value for char in "\r\n"):
        raise ValueError("API keys must not contain newlines")
    return value


def _set_env_values(path: Path, values: dict[str, str]) -> None:
    existing = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    pending = dict(values)
    output: list[str] = []
    for line in existing:
        if "=" not in line or line.lstrip().startswith("#"):
            output.append(line)
            continue
        name = line.split("=", 1)[0].strip()
        if name in pending:
            output.append(f"{name}={pending.pop(name)}")
        else:
            output.append(line)
    if output and output[-1] != "":
        output.append("")
    output.extend(f"{name}={value}" for name, value in pending.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")


def configure_template(
    *,
    template: Path,
    output: Path,
    env_file: Path,
    primary_url: str,
    primary_keys: list[str],
    primary_models: dict[str, str],
    secondary_url: str | None,
    secondary_keys: list[str],
    balanced_model: str,
    local_url: str | None,
    local_model: str | None,
) -> None:
    if not primary_keys or not _clean_secret(primary_keys[0]):
        raise ValueError("At least one primary API key is required")
    if len(primary_keys) > 3 or len(secondary_keys) > 3:
        raise ValueError("The template supports at most three rotating keys per provider")
    required_models = {"classifier", "economy", "frontier"}
    if required_models != set(primary_models) or any(not str(value).strip() for value in primary_models.values()):
        raise ValueError("Primary model IDs must define classifier, economy, and frontier")
    if not balanced_model.strip():
        raise ValueError("A balanced model ID is required")

    data = yaml.safe_load(template.read_text(encoding="utf-8-sig"))
    data["providers"]["cloud_primary"]["base_url"] = _valid_url(primary_url)
    for alias, model_id in primary_models.items():
        data["models"][alias]["provider"] = "cloud_primary"
        data["models"][alias]["model"] = model_id.strip()

    if secondary_url:
        data["providers"]["cloud_secondary"]["base_url"] = _valid_url(secondary_url)
        if not secondary_keys or not _clean_secret(secondary_keys[0]):
            raise ValueError("The secondary API requires at least one key")
        data["models"]["balanced"]["provider"] = "cloud_secondary"
    else:
        data["models"]["balanced"]["provider"] = "cloud_primary"
    data["models"]["balanced"]["model"] = balanced_model.strip()

    if local_url and local_model:
        data["providers"]["local_runtime"]["base_url"] = _valid_url(local_url)
        data["models"]["local"]["model"] = local_model.strip()

    output.parent.mkdir(parents=True, exist_ok=True)
    header = "# Generated locally by scripts/configure.py. Do not commit this private model catalog.\n"
    output.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    env_values = {"AMG_CONFIG": output.as_posix()}
    for index, name in enumerate(("PRIMARY_API_KEY", "PRIMARY_API_KEY_2", "PRIMARY_API_KEY_3")):
        env_values[name] = _clean_secret(primary_keys[index]) if index < len(primary_keys) else ""
    for index, name in enumerate(("SECONDARY_API_KEY", "SECONDARY_API_KEY_2", "SECONDARY_API_KEY_3")):
        env_values[name] = _clean_secret(secondary_keys[index]) if index < len(secondary_keys) else ""
    _set_env_values(env_file, env_values)


def _ask(label: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or (default or "")


def _keys(label: str, *, required: bool) -> list[str]:
    values: list[str] = []
    first = getpass.getpass(f"{label} API key: ").strip()
    if required and not first:
        raise ValueError(f"{label} API key is required")
    if first:
        values.append(first)
        for number in (2, 3):
            value = getpass.getpass(f"{label} API key {number} (optional): ").strip()
            if value:
                values.append(value)
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a private, ready-to-run AMG config without editing the public template.")
    parser.add_argument("--template", type=Path, default=Path("config/models.yaml"))
    parser.add_argument("--output", type=Path, default=Path("config/user-models.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args()

    print("Configure the primary API. Secrets are hidden while typing and are written only to .env.")
    primary_url = _ask("Primary API base URL")
    primary_keys = _keys("Primary", required=True)
    primary_models = {
        "classifier": _ask("Classifier model ID"),
        "economy": _ask("Economy/fast model ID"),
        "frontier": _ask("Frontier/strong model ID"),
    }
    balanced_model = _ask("Balanced model ID")

    secondary_url = _ask("Secondary API base URL (optional)")
    secondary_keys = _keys("Secondary", required=False) if secondary_url else []
    local_url = _ask("Local API base URL (optional)", "http://127.0.0.1:11434")
    local_model = _ask("Local model ID (optional)") if local_url else ""

    configure_template(
        template=args.template,
        output=args.output,
        env_file=args.env_file,
        primary_url=primary_url,
        primary_keys=primary_keys,
        primary_models=primary_models,
        secondary_url=secondary_url or None,
        secondary_keys=secondary_keys,
        balanced_model=balanced_model,
        local_url=local_url if local_model else None,
        local_model=local_model or None,
    )
    print(f"Configuration written to {args.output}. Run scripts/doctor.py, then start the gateway.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
