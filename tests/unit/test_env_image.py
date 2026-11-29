"""Building the environment's image: the project's Dockerfile and the package layer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from narratty.env_image import (
    Layer,
    build_layer,
    detect_package_manager,
    grants,
    layer_dockerfile,
    layer_tag,
)
from narratty.environment import EngineClient, ImageInfo, prepare_image
from narratty.errors import UsageError
from narratty.spec.model import Environment
from tests.unit.test_environment import IMAGE, FakeEngine


def test_package_manager_is_detected_once(tmp_path: Path) -> None:
    engine = FakeEngine({("docker", "run"): (0, "apt-get\n")})
    image = ImageInfo("img", "sha256:1", "amd64")
    assert detect_package_manager(EngineClient("docker", engine), image, cache=tmp_path) == "apt"
    assert detect_package_manager(EngineClient("docker", engine), image, cache=tmp_path) == "apt"
    assert len(engine.calls) == 1
    none = FakeEngine({("docker", "run"): (1, "")})
    with pytest.raises(UsageError, match="no package manager"):
        detect_package_manager(
            EngineClient("docker", none), ImageInfo("distroless", "sha256:2", "amd64"), cache=tmp_path
        )


def test_layer_dockerfile() -> None:
    image = ImageInfo("acme/dev:1", "sha256:1", "amd64", "dev")
    dockerfile = layer_dockerfile(image, Layer("apk", ["jq", "bat"], ["echo hi > /etc/motd"]))
    assert dockerfile.splitlines() == [
        "FROM acme/dev:1",
        "USER root",
        "RUN apk add --no-cache jq bat",
        "RUN echo hi > /etc/motd",
        "USER dev",
    ]
    root = ImageInfo("x", "sha256:1", "amd64")
    assert "USER" not in layer_dockerfile(root, Layer(None, [], ["true"])).splitlines()[-1]
    assert "rm -rf /var/lib/apt/lists/*" in layer_dockerfile(root, Layer("apt", ["jq"], []))


def test_layer_tag_changes_with_its_inputs() -> None:
    first, second = ImageInfo("x", "sha256:1", "amd64"), ImageInfo("x", "sha256:2", "amd64")
    base = layer_tag(first, Layer("apt", ["jq"], []))
    assert base.startswith("narratty-env:")
    assert base == layer_tag(first, Layer("apt", ["jq"], []))
    assert base != layer_tag(second, Layer("apt", ["jq"], []))
    assert base != layer_tag(first, Layer("apt", ["jq", "bat"], []))


def test_layer_is_built_only_when_missing(tmp_path: Path) -> None:
    environment = Environment(image="acme/dev:1", packages=["jq"], package_manager="apk")
    missing = FakeEngine({("docker", "image", "inspect"): (1, "")})
    image = ImageInfo("acme/dev:1", "sha256:1", "amd64", "dev")
    tag = build_layer(environment, image, EngineClient("docker", missing), cache=tmp_path)
    build = missing.called("docker", "build")
    assert build and build[0][:4] == ["docker", "build", "--tag", tag]
    present = FakeEngine()
    build_layer(environment, image, EngineClient("docker", present), cache=tmp_path)
    assert not present.called("docker", "build")


def test_prepare_image_layers_packages(tmp_path: Path) -> None:
    engine = FakeEngine(
        {("docker", "image", "inspect"): (0, json.dumps([IMAGE])), ("docker", "run"): (0, "apk\n")}
    )
    environment = Environment(image="acme/dev:1", packages=["jq"])
    image = prepare_image(environment, EngineClient("docker", engine), rebuild=True)
    assert image.ref.startswith("narratty-env:")
    assert engine.called("docker", "build")


def test_grants() -> None:
    assert grants(Environment(image="x")) == []
    (line,) = grants(Environment(image="x", packages=["jq", "bat"], setup=["a", "b"]))
    assert "root with network access" in line and "jq, bat" in line and "2 setup commands" in line
