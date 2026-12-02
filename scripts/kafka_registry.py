"""
Kafka Topic Registry
Tracks all Kafka topics, producers, consumers, and event types

Fixed in v1.1:
- Rolls up class-level produces/consumes into topic-centric view
- Extracts default values from ${topics.X:default-value}
- Scans @Value("${topics.X}") fields for topic names
- Scans application.yml for topic property definitions
- Better producer detection: .send(variableName, ...) traced to constants
- Detects topic constants: public static final String TOPIC = "..."

v2.0 (AST):
- Extraction is now tree-sitter/AST based (java_ast.py) instead of regex
  over raw source. Fixes false positives from the old dotted-string-literal
  scan and from the loose "implements" substring check for event classes.
- extract_kafka_info_ast() is also called by manifest_indexer.py so both
  the manifest's summary-level kafka_topics field and this full registry
  come from a single, accurate source instead of two divergent regex passes.
"""

import os
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import java_ast

try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False
    print("Note: PyYAML not installed. Install with: pip3 install pyyaml")
    print("      YML topic resolution will be skipped.")

_NON_TOPIC_SEND_ARGS = (
    'null', 'key', 'message', 'event', 'data', 'payload',
    'record', 'value', 'msg', 'request', 'response',
)

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")
KAFKA_REGISTRY_FILE = os.path.join(DATA_DIR, "kafka_registry.json")


def _resolve_placeholder(placeholder: str) -> Tuple[str, str]:
    """
    Extract property key and default value from a Spring placeholder.
    ${topics.audit.events:audit-log} -> ("topics.audit.events", "audit-log")
    ${topics.ctds.topic-bsv-transaction} -> ("topics.ctds.topic-bsv-transaction", "")
    """
    # Strip ${ and }
    inner = placeholder.strip()
    if inner.startswith("${"):
        inner = inner[2:]
    if inner.endswith("}"):
        inner = inner[:-1]

    if ":" in inner:
        key, default = inner.split(":", 1)
        return key.strip(), default.strip()
    return inner.strip(), ""


def _load_yml_topics(service_path: str) -> Dict[str, str]:
    """
    Load topic definitions from application.yml files.
    Returns: {property.path: topic-name}
    Example: {"topics.audit.events": "audit-log"}
    """
    topics = {}

    if not YAML_AVAILABLE:
        return topics

    for yml_name in ["application.yml", "application.yaml"]:
        yml_path = os.path.join(service_path, "src/main/resources", yml_name)
        if not os.path.exists(yml_path):
            continue

        try:
            with open(yml_path, 'r') as f:
                data = yaml.safe_load(f)

            if not data or not isinstance(data, dict):
                continue

            # Recursively flatten nested YAML into dotted keys
            _flatten_yaml(data, "", topics)
        except Exception:
            pass

    # Also check profile-specific YMLs
    resources_dir = os.path.join(service_path, "src/main/resources")
    if os.path.exists(resources_dir):
        for yml_file in Path(resources_dir).glob("application-*.yml"):
            try:
                with open(yml_file, 'r') as f:
                    data = yaml.safe_load(f)
                if data and isinstance(data, dict):
                    _flatten_yaml(data, "", topics)
            except Exception:
                pass

    return topics


def _flatten_yaml(data: dict, prefix: str, result: dict):
    """Flatten nested YAML dict into dotted keys"""
    for key, value in data.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            _flatten_yaml(value, full_key, result)
        elif isinstance(value, str):
            result[full_key] = value
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, str):
                    result[f"{full_key}[{i}]"] = item


def extract_kafka_info_ast(pf: "java_ast.ParsedJavaFile", class_name: str, service_name: str,
                            yml_topics: Dict[str, str] = None) -> Optional[Dict]:
    """Extract Kafka-related information from a parsed class (AST-based).

    Same output shape as the old regex-based extract_kafka_info():
    {"produces": [...], "consumes": [...], "class_name": ..., "service": ...,
     "is_event_class": True (optional)} or None if nothing Kafka-related found.
    """
    kafka_info = {
        "produces": [],
        "consumes": [],
        "class_name": class_name,
        "service": service_name
    }

    has_kafka = False
    yml_topics = yml_topics or {}

    # ---- Collect topic constants defined in this class ----
    # public static final String TOPIC_NAME = "my-topic";
    topic_constants = {}
    for f in pf.fields:
        if f.type == "String" and f.is_static() and f.is_final() and f.initializer:
            if f.initializer.startswith('"') and f.initializer.endswith('"'):
                topic_constants[f.name] = f.initializer[1:-1]

    # ---- Collect @Value injected topic fields ----
    # @Value("${topics.ctds.topic-bsv-transaction-sync}")
    # private String bsvTransactionTopic;
    value_fields = {}
    for f in pf.fields:
        if f.type != "String":
            continue
        value_ann = f.annotation("Value")
        if value_ann is None:
            continue
        placeholder = value_ann.args.get("_positional")
        if not placeholder or not placeholder.startswith("${"):
            continue
        prop_key, default_val = _resolve_placeholder(placeholder)
        resolved = yml_topics.get(prop_key, default_val) or placeholder
        value_fields[f.name] = resolved

    # ---- Detect @KafkaListener consumers ----
    for m in pf.methods:
        listener_ann = m.annotation("KafkaListener")
        if listener_ann is None:
            continue
        has_kafka = True

        topics_arg = listener_ann.args.get("topics") or listener_ann.args.get("topic")

        if isinstance(topics_arg, list):
            # topics = {"t1", "t2"} or topics = {CONST1, CONST2}
            for raw in topics_arg:
                resolved = _resolve_topic(raw, topic_constants, value_fields, yml_topics)
                if resolved not in kafka_info["consumes"]:
                    kafka_info["consumes"].append(resolved)
        elif isinstance(topics_arg, str):
            # topics = "topic-name" or topics = CONST_NAME
            resolved = _resolve_topic(topics_arg, topic_constants, value_fields, yml_topics)
            if resolved not in kafka_info["consumes"]:
                kafka_info["consumes"].append(resolved)

    # ---- Detect KafkaTemplate producers ----
    has_kafka_template = pf.has_text("KafkaTemplate") or pf.has_text("kafkaTemplate")
    if has_kafka_template:
        for call in pf.method_invocations("send"):
            if not call.args:
                continue
            first_arg = call.args[0].strip()

            if first_arg.startswith('"') and first_arg.endswith('"'):
                topic = first_arg[1:-1]
                has_kafka = True
                if topic not in kafka_info["produces"]:
                    kafka_info["produces"].append(topic)
                continue

            # CONSTANT_NAME or variableName reference (bare identifier only -
            # skip complex first-arg expressions like `PREFIX + "x"` rather
            # than mis-attributing them to a single truncated token)
            var_name = first_arg
            if not var_name.isidentifier():
                continue
            has_kafka = True
            if var_name in topic_constants:
                if topic_constants[var_name] not in kafka_info["produces"]:
                    kafka_info["produces"].append(topic_constants[var_name])
            elif var_name in value_fields:
                if value_fields[var_name] not in kafka_info["produces"]:
                    kafka_info["produces"].append(value_fields[var_name])
            elif var_name not in _NON_TOPIC_SEND_ARGS:
                topic_name = f"[variable:{var_name}]"
                if topic_name not in kafka_info["produces"]:
                    kafka_info["produces"].append(topic_name)

    # ---- Detect event classes ----
    if "Serializable" in pf.implements or pf.implements:
        event_keywords = ["Event", "Message", "Payload", "Notification"]
        if any(kw in class_name for kw in event_keywords):
            kafka_info["is_event_class"] = True
            has_kafka = True

    return kafka_info if has_kafka else None


def _resolve_topic(raw: str, constants: Dict, value_fields: Dict,
                   yml_topics: Dict) -> str:
    """Try to resolve a topic string to its actual name"""
    # Already a plain topic name
    if not raw.startswith("${") and raw not in constants:
        return raw

    # It's a constant reference
    if raw in constants:
        return constants[raw]

    # It's a Spring placeholder
    if raw.startswith("${"):
        prop_key, default_val = _resolve_placeholder(raw)

        # Try yml resolution
        if prop_key in yml_topics:
            return yml_topics[prop_key]

        # Use default value if available
        if default_val:
            return default_val

    return raw


def build_kafka_registry(manifest: dict) -> Dict:
    """Build complete Kafka topic registry"""
    registry = {
        "_meta": {
            "generated_by": "kafka-registry",
            "project_root": PROJECT_ROOT,
            "version": "1.1"
        },
        "topics": {},
        "services": {},
        "topic_properties": {}  # raw property -> resolved name mapping
    }

    services = manifest.get("services", {})

    for svc_name, svc_info in services.items():
        service_path = os.path.join(PROJECT_ROOT, svc_info["path"])

        if not os.path.exists(service_path):
            continue

        # Load application.yml topic definitions
        yml_topics = _load_yml_topics(service_path)

        # Track any topic-related properties for reference
        for key, value in yml_topics.items():
            if "topic" in key.lower() or "kafka" in key.lower():
                registry["topic_properties"][f"{svc_name}:{key}"] = value

        # Scan Java files
        java_files = list(Path(service_path).rglob("*.java"))
        java_files = [f for f in java_files if "/build/" not in str(f)]

        all_produces: Set[str] = set()
        all_consumes: Set[str] = set()
        class_info = []

        for java_file in java_files:
            try:
                pf = java_ast.parse_file(java_file)
                if pf is None:
                    continue
                class_name = java_file.stem

                kafka_info = extract_kafka_info_ast(
                    pf, class_name, svc_name, yml_topics
                )
                if kafka_info:
                    class_info.append(kafka_info)
                    # Roll up class-level topics into service-level
                    for t in kafka_info.get("produces", []):
                        all_produces.add(t)
                    for t in kafka_info.get("consumes", []):
                        all_consumes.add(t)

            except Exception:
                pass

        # Also include manifest-level topics (from manifest_indexer)
        manifest_produces = svc_info.get("kafka_topics", {}).get("produces", [])
        manifest_consumes = svc_info.get("kafka_topics", {}).get("consumes", [])
        all_produces.update(manifest_produces)
        all_consumes.update(manifest_consumes)

        if all_produces or all_consumes or class_info:
            registry["services"][svc_name] = {
                "produces": sorted(all_produces),
                "consumes": sorted(all_consumes),
                "classes": [c for c in class_info
                            if c.get("produces") or c.get("consumes")]
            }

    # Build topic-centric view from ALL sources
    for svc_name, data in registry.get("services", {}).items():
        for topic in data.get("produces", []):
            if topic not in registry["topics"]:
                registry["topics"][topic] = {"producers": [], "consumers": []}
            if svc_name not in registry["topics"][topic]["producers"]:
                registry["topics"][topic]["producers"].append(svc_name)

        for topic in data.get("consumes", []):
            if topic not in registry["topics"]:
                registry["topics"][topic] = {"producers": [], "consumers": []}
            if svc_name not in registry["topics"][topic]["consumers"]:
                registry["topics"][topic]["consumers"].append(svc_name)

    return registry


if __name__ == "__main__":
    import json

    # Load manifest
    manifest_path = os.path.join(DATA_DIR, "project-manifest.json")
    with open(manifest_path, 'r') as f:
        manifest = json.load(f)

    print("=== Building Kafka Topic Registry (v1.1) ===")
    registry = build_kafka_registry(manifest)

    # Save registry
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(KAFKA_REGISTRY_FILE, 'w') as f:
        json.dump(registry, f, indent=2)

    print(f"\n✅ Kafka registry written to {KAFKA_REGISTRY_FILE}")
    print(f"   Topics: {len(registry['topics'])}")
    print(f"   Services with Kafka: {len(registry['services'])}")

    # Count resolved vs unresolved
    resolved = 0
    unresolved = 0
    for topic in registry["topics"]:
        if topic.startswith("${") or topic.startswith("[variable:"):
            unresolved += 1
        else:
            resolved += 1

    print(f"   Resolved topics: {resolved}")
    print(f"   Unresolved (placeholder/variable): {unresolved}")

    if registry.get("topic_properties"):
        print(f"   Topic properties from YML: {len(registry['topic_properties'])}")

    # Print topic flow
    for topic, data in sorted(registry.get("topics", {}).items()):
        producers = ", ".join(data.get("producers", [])) or "none"
        consumers = ", ".join(data.get("consumers", [])) or "none"
        marker = "  " if not topic.startswith("${") else "⚠ "
        print(f"\n  {marker}{topic}:")
        print(f"      Produced by: {producers}")
        print(f"      Consumed by: {consumers}")

    if len(registry["topics"]) == 0:
        print("\n  ⚠️  WARNING: No topics found!")