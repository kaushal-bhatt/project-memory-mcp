"""
Configuration Tracker
Tracks configuration properties, application.yml settings, and environment variables

v2.0 (AST): @ConfigurationProperties detection and field extraction is now
tree-sitter/AST based (java_ast.py) instead of regex. The old field regex's
type character class didn't include `[`/`]`, so array-typed fields
(`String[] x;`) were silently dropped; it also scanned the whole file's
text rather than the class's own field_declarations, so nested classes'
fields could leak in. Dockerfile ENV var scanning stays regex-based since
it's not Java source.
"""

import os
import re
from pathlib import Path
from typing import Dict, List

import java_ast

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")
CONFIG_REGISTRY_FILE = os.path.join(DATA_DIR, "config_registry.json")


def extract_config_properties(service_path: str, service_name: str) -> Dict:
    """Extract configuration information from a service"""
    config = {
        "service": service_name,
        "properties_classes": [],
        "application_yml": {},
        "environment_vars": []
    }

    # Find @ConfigurationProperties classes
    java_files = list(Path(service_path).rglob("*.java"))
    java_files = [f for f in java_files if "/build/" not in str(f)]

    for java_file in java_files:
        try:
            pf = java_ast.parse_file(java_file)
            if pf is None:
                continue
            class_name = java_file.stem

            # Find @ConfigurationProperties
            config_ann = pf.class_annotation("ConfigurationProperties")
            if config_ann is not None:
                prefix = (
                    config_ann.args.get("prefix")
                    or config_ann.args.get("value")
                    or config_ann.args.get("_positional")
                    or ""
                )

                props_class = {
                    "class_name": class_name,
                    "prefix": prefix,
                    "file_path": str(java_file).replace(PROJECT_ROOT, "")
                }

                # Extract properties (bindable instance fields declared directly
                # on this class - static fields like logger constants aren't
                # real Spring Boot @ConfigurationProperties bindings)
                props_class["properties"] = [
                    f.name for f in pf.fields
                    if any(mod in f.modifiers for mod in ("private", "public", "protected"))
                    and not f.is_static()
                ]

                config["properties_classes"].append(props_class)

        except Exception:
            pass

    # Check for application.yml / application.properties
    for config_file in ["application.yml", "application.yaml", "application.properties"]:
        config_path = os.path.join(service_path, "src/main/resources", config_file)
        if os.path.exists(config_path):
            with open(config_path, 'r') as f:
                config["application_yml"][config_file] = f.read()

    # Check for Dockerfile or docker-compose.yml
    docker_file = os.path.join(service_path, "Dockerfile")
    if os.path.exists(docker_file):
        with open(docker_file, 'r') as f:
            docker_content = f.read()
            # Extract ENV variables
            env_vars = re.findall(r'ENV\s+(\w+)', docker_content)
            config["environment_vars"].extend(env_vars)

    return config


def build_config_registry(manifest: dict) -> Dict:
    """Build complete configuration registry"""
    registry = {
        "_meta": {
            "generated_by": "config-registry",
            "project_root": PROJECT_ROOT,
            "version": "1.0"
        },
        "services": {}
    }

    services = manifest.get("services", {})

    for svc_name, svc_info in services.items():
        service_path = os.path.join(PROJECT_ROOT, svc_info["path"])

        if not os.path.exists(service_path):
            continue

        config = extract_config_properties(service_path, svc_name)

        if config["properties_classes"] or config["application_yml"]:
            registry["services"][svc_name] = config

    return registry


if __name__ == "__main__":
    import json

    # Load manifest
    manifest_path = os.path.join(DATA_DIR, "project-manifest.json")
    with open(manifest_path, 'r') as f:
        manifest = json.load(f)

    print("=== Building Configuration Registry ===")
    registry = build_config_registry(manifest)

    # Save registry
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CONFIG_REGISTRY_FILE, 'w') as f:
        json.dump(registry, f, indent=2)

    print(f"\n✅ Config registry written to {CONFIG_REGISTRY_FILE}")
    print(f"   Services with config: {len(registry['services'])}")

    for svc, data in registry.get("services", {}).items():
        print(f"\n  {svc}:")
        print(f"    Properties classes: {len(data['properties_classes'])}")
        for props in data["properties_classes"]:
            print(f"      - {props['class_name']}: {props['prefix']}")
