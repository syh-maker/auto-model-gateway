from pathlib import Path

import yaml

from scripts.configure import configure_template


def test_configure_template_writes_private_user_config_and_rotating_keys(tmp_path: Path):
    template = Path(__file__).resolve().parents[1] / "config" / "models.yaml"
    output = tmp_path / "user-models.yaml"
    env_file = tmp_path / ".env"
    env_file.write_text("AMG_CONFIG=config/models.yaml\nAMG_API_KEY=gateway\n", encoding="utf-8")

    configure_template(
        template=template,
        output=output,
        env_file=env_file,
        primary_url="https://primary.example/v1",
        primary_keys=["primary-one", "primary-two"],
        primary_models={"classifier": "small", "economy": "fast", "frontier": "strong"},
        secondary_url="https://secondary.example/v1",
        secondary_keys=["secondary-one"],
        balanced_model="balanced-model",
        local_url=None,
        local_model=None,
    )

    data = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert data["providers"]["cloud_primary"]["base_url"] == "https://primary.example/v1"
    assert data["providers"]["cloud_secondary"]["base_url"] == "https://secondary.example/v1"
    assert data["models"]["economy"]["model"] == "fast"
    assert data["models"]["balanced"]["model"] == "balanced-model"
    assert data["models"]["balanced"]["provider"] == "cloud_secondary"

    env_text = env_file.read_text(encoding="utf-8")
    assert "AMG_CONFIG=" + output.as_posix() in env_text
    assert "PRIMARY_API_KEY=primary-one" in env_text
    assert "PRIMARY_API_KEY_2=primary-two" in env_text
    assert "SECONDARY_API_KEY=secondary-one" in env_text


def test_configure_template_routes_balanced_to_primary_when_no_secondary_api(tmp_path: Path):
    template = Path(__file__).resolve().parents[1] / "config" / "models.yaml"
    output = tmp_path / "user-models.yaml"
    env_file = tmp_path / ".env"

    configure_template(
        template=template,
        output=output,
        env_file=env_file,
        primary_url="https://only.example/v1",
        primary_keys=["only-key"],
        primary_models={"classifier": "small", "economy": "fast", "frontier": "strong"},
        secondary_url=None,
        secondary_keys=[],
        balanced_model="middle",
        local_url=None,
        local_model=None,
    )

    data = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert data["models"]["balanced"]["provider"] == "cloud_primary"
    assert data["models"]["balanced"]["model"] == "middle"
