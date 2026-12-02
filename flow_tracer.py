"""
Flow Tracer
Traces the complete call chain for an API endpoint:
  Controller → Service → Repository → DB Table → Kafka Topic → Downstream Consumer

Reads actual Java files to resolve injection dependencies.
"""

import os
import re
import json
from pathlib import Path
from typing import Dict, List, Optional

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")


def _load_json(name: str) -> Dict:
    """Load a registry JSON file"""
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return {}
    with open(path, 'r') as f:
        return json.load(f)


def _find_java_file(service_path: str, class_name: str) -> Optional[Path]:
    """Find a Java file by class name within a service"""
    matches = list(Path(service_path).rglob(f"**/{class_name}.java"))
    matches = [m for m in matches if "/build/" not in str(m) and "/test/" not in str(m)]
    return matches[0] if matches else None


def _extract_injected_fields(content: str) -> List[Dict]:
    """
    Extract injected dependencies from a class.
    Spring with Lombok @RequiredArgsConstructor uses: private final XService xService;
    Also handles @Autowired fields.
    """
    fields = []

    # Pattern 1: private final Type fieldName; (constructor injection via Lombok)
    final_pattern = re.compile(
        r'private\s+final\s+([\w<>,\s]+?)\s+(\w+)\s*;'
    )
    for m in final_pattern.finditer(content):
        field_type = m.group(1).strip()
        field_name = m.group(2).strip()
        # Skip primitive/common types
        if field_type in ('String', 'int', 'long', 'boolean', 'Integer', 'Long',
                          'Boolean', 'Logger', 'ObjectMapper'):
            continue
        fields.append({"type": field_type, "name": field_name})

    # Pattern 2: @Autowired Type fieldName;
    autowired_pattern = re.compile(
        r'@Autowired\s+(?:private\s+)?(\w+)\s+(\w+)\s*;'
    )
    for m in autowired_pattern.finditer(content):
        field_type = m.group(1).strip()
        field_name = m.group(2).strip()
        if not any(f["name"] == field_name for f in fields):
            fields.append({"type": field_type, "name": field_name})

    return fields


def _classify_dependency(type_name: str) -> str:
    """Classify a dependency type: service, repository, client, template, other"""
    lower = type_name.lower()
    if 'repository' in lower:
        return 'repository'
    elif 'service' in lower:
        return 'service'
    elif 'client' in lower or 'feign' in lower:
        return 'feign_client'
    elif 'kafkatemplate' in lower or 'kafkaproducer' in lower:
        return 'kafka_producer'
    elif 'mapper' in lower:
        return 'mapper'
    elif 'validator' in lower:
        return 'validator'
    else:
        return 'other'


def trace_endpoint_flow(endpoint: str, http_method: str = None) -> Dict:
    """
    Trace the full call chain for an API endpoint.

    Args:
        endpoint: The endpoint path, e.g. "/api/v1/orders/create"
                  or partial match like "trades" or "payment"
        http_method: Optional HTTP method filter (GET, POST, PUT, DELETE)

    Returns:
        Full trace: controller → services → repositories → tables → kafka → consumers
    """
    manifest = _load_json("project-manifest.json")
    feign_registry = _load_json("feign_registry.json")
    kafka_registry = _load_json("kafka_registry.json")
    schema_registry = _load_json("schema_registry.json")

    if not manifest:
        return {"error": "Project manifest not found. Run indexer first."}

    endpoint_lower = endpoint.lower().strip()
    # Normalize: strip leading slash for matching
    if endpoint_lower.startswith("/"):
        endpoint_lower = endpoint_lower[1:]

    # ---- Step 1: Find matching endpoint and controller ----
    matches = []

    for svc_name, svc_info in manifest.get("services", {}).items():
        for ep in svc_info.get("api_endpoints", []):
            # ep format: "POST /api/v1/..."
            parts = ep.split(" ", 1)
            ep_method = parts[0] if len(parts) > 1 else ""
            ep_path = parts[1] if len(parts) > 1 else parts[0]

            # Match by path (partial match)
            if endpoint_lower in ep_path.lower() or ep_path.lower().endswith(endpoint_lower):
                if http_method and ep_method.upper() != http_method.upper():
                    continue
                matches.append({
                    "service": svc_name,
                    "endpoint": ep,
                    "method": ep_method,
                    "path": ep_path
                })

    if not matches:
        return {
            "error": f"No endpoint found matching '{endpoint}'",
            "hint": "Use list_all_endpoints() to see available endpoints"
        }

    # Take the best match (shortest path that contains the query = most specific)
    matches.sort(key=lambda x: len(x["path"]))
    best = matches[0]
    svc_name = best["service"]
    svc_info = manifest["services"][svc_name]
    service_path = os.path.join(PROJECT_ROOT, svc_info["path"])

    result = {
        "endpoint": best["endpoint"],
        "service": svc_name,
        "all_matches": [m["endpoint"] for m in matches[:5]],
        "chain": []
    }

    # ---- Step 2: Find the controller ----
    controller_name = None
    controller_content = None
    best_ctrl_score = -1

    for ctrl_name in svc_info.get("controllers", []):
        ctrl_file = _find_java_file(service_path, ctrl_name)
        if not ctrl_file:
            continue

        content = ctrl_file.read_text(errors="ignore")
        score = 0

        # Extract class-level @RequestMapping base path
        base_mapping = re.search(r'@RequestMapping\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', content)
        base_path = base_mapping.group(1) if base_mapping else ""

        # Score 1: Does the endpoint path start with this controller's base path?
        if base_path and best["path"].startswith(base_path):
            score += 20

        # Score 2: Does any method mapping in this controller match the endpoint?
        method_paths = re.findall(
            r'@(?:Get|Post|Put|Delete|Patch)Mapping\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']',
            content
        )
        for mp in method_paths:
            full_method_path = base_path + mp
            if full_method_path and best["path"] == full_method_path:
                score += 50  # exact match
            elif full_method_path and full_method_path in best["path"]:
                score += 10

        # Score 3: Does the full endpoint path appear as a string literal?
        if best["path"] in content:
            score += 15

        if score > best_ctrl_score:
            best_ctrl_score = score
            controller_name = ctrl_name
            controller_content = content

    if not controller_name:
        # Last resort fallback
        if svc_info.get("controllers"):
            controller_name = svc_info["controllers"][0]
            ctrl_file = _find_java_file(service_path, controller_name)
            if ctrl_file:
                controller_content = ctrl_file.read_text(errors="ignore")

    if controller_name:
        result["chain"].append({
            "layer": "controller",
            "class": controller_name,
            "role": "Handles HTTP request"
        })

    # ---- Step 3: Find injected services in the controller ----
    services_called = []

    if controller_content:
        injected = _extract_injected_fields(controller_content)
        for dep in injected:
            dep_type = _classify_dependency(dep["type"])
            if dep_type == 'service':
                services_called.append(dep)
                result["chain"].append({
                    "layer": "service",
                    "class": dep["type"],
                    "field": dep["name"],
                    "role": "Business logic"
                })
            elif dep_type == 'feign_client':
                result["chain"].append({
                    "layer": "feign_client",
                    "class": dep["type"],
                    "field": dep["name"],
                    "role": "Calls external/other service"
                })

    # ---- Step 4: For each service, find repositories and kafka ----
    repositories_found = []
    kafka_topics_found = []

    for svc_dep in services_called:
        svc_class_name = svc_dep["type"]

        # Try to find the service implementation
        # Convention: XService → XServiceImpl
        impl_name = svc_class_name
        if not impl_name.endswith("Impl"):
            impl_name = svc_class_name + "Impl"

        svc_file = _find_java_file(service_path, impl_name)
        if not svc_file:
            svc_file = _find_java_file(service_path, svc_class_name)
        if not svc_file:
            continue

        svc_content = svc_file.read_text(errors="ignore")
        svc_injected = _extract_injected_fields(svc_content)

        for dep in svc_injected:
            dep_type = _classify_dependency(dep["type"])

            if dep_type == 'repository':
                repositories_found.append(dep)
                result["chain"].append({
                    "layer": "repository",
                    "class": dep["type"],
                    "field": dep["name"],
                    "called_from": svc_class_name,
                    "role": "Database access"
                })

            elif dep_type == 'kafka_producer':
                result["chain"].append({
                    "layer": "kafka_producer",
                    "class": dep["type"],
                    "called_from": svc_class_name,
                    "role": "Produces Kafka events"
                })

            elif dep_type == 'feign_client':
                result["chain"].append({
                    "layer": "feign_client",
                    "class": dep["type"],
                    "called_from": svc_class_name,
                    "role": "Calls external/other service"
                })

    # ---- Step 5: Map repositories → entities → tables ----
    entities = schema_registry.get("entities", {})
    tables = []

    for repo in repositories_found:
        repo_name = repo["type"]
        # Convention: XRepository → X entity
        entity_prefix = repo_name.replace("Repository", "")

        for entity_name, entity_data in entities.items():
            if entity_name.startswith(entity_prefix) or entity_prefix in entity_name:
                table_name = entity_data.get("table", "")
                col_count = len(entity_data.get("columns", []))
                tables.append({
                    "entity": entity_name,
                    "table": table_name,
                    "columns": col_count,
                    "service": entity_data.get("service", "")
                })
                result["chain"].append({
                    "layer": "database",
                    "entity": entity_name,
                    "table": table_name,
                    "columns": col_count,
                    "role": f"Reads/writes {table_name}"
                })
                break

    # ---- Step 6: Find Kafka topics for this service ----
    svc_kafka = kafka_registry.get("services", {}).get(svc_name, {})
    produced_topics = svc_kafka.get("produces", [])
    consumed_topics = svc_kafka.get("consumes", [])

    for topic in produced_topics:
        # Find consumers of this topic
        topic_info = kafka_registry.get("topics", {}).get(topic, {})
        consumers = topic_info.get("consumers", [])

        result["chain"].append({
            "layer": "kafka_topic",
            "topic": topic,
            "direction": "produces",
            "consumed_by": consumers,
            "role": f"Event published → consumed by {', '.join(consumers) if consumers else 'unknown'}"
        })

    # ---- Step 7: Find Feign callers (who calls this service) ----
    feign_callers = []
    call_graph = feign_registry.get("call_graph", {})

    # Check various name formats the service might be registered under
    for target_key, info in call_graph.items():
        if svc_name in target_key or target_key in svc_name:
            feign_callers.extend(info.get("called_by", []))

    if feign_callers:
        result["called_by_via_feign"] = sorted(set(feign_callers))

    # ---- Build summary ----
    result["summary"] = {
        "endpoint": best["endpoint"],
        "controller": controller_name,
        "services": [s["type"] for s in services_called],
        "repositories": [r["type"] for r in repositories_found],
        "tables": [t["table"] for t in tables],
        "kafka_produces": produced_topics,
        "kafka_consumes": consumed_topics,
        "feign_callers": feign_callers
    }

    return result


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        endpoint = sys.argv[1]
        method = sys.argv[2] if len(sys.argv) > 2 else None
    else:
        endpoint = "trades"
        method = None

    print(f"=== Tracing endpoint: {endpoint} {method or ''} ===\n")
    result = trace_endpoint_flow(endpoint, method)

    if "error" in result:
        print(f"Error: {result['error']}")
        if "hint" in result:
            print(f"Hint: {result['hint']}")
    else:
        print(f"Endpoint: {result['endpoint']}")
        print(f"Service: {result['service']}")
        print(f"\nCall chain:")
        for step in result.get("chain", []):
            layer = step["layer"]
            if layer == "controller":
                print(f"  1. [{layer}] {step['class']} — {step['role']}")
            elif layer == "service":
                print(f"  2. [{layer}] {step['class']} — {step['role']}")
            elif layer == "repository":
                print(f"  3. [{layer}] {step['class']} (from {step.get('called_from', '?')}) — {step['role']}")
            elif layer == "database":
                print(f"  4. [{layer}] {step['entity']} → {step['table']} ({step['columns']} columns)")
            elif layer == "kafka_topic":
                print(f"  5. [{layer}] {step['topic']} ({step['direction']}) → {step.get('consumed_by', [])}")
            elif layer == "feign_client":
                print(f"  ↗  [{layer}] {step['class']} — {step['role']}")

        if result.get("called_by_via_feign"):
            print(f"\nThis service is called by: {', '.join(result['called_by_via_feign'])}")

        print(f"\nSummary:")
        summary = result.get("summary", {})
        for key, val in summary.items():
            if val:
                print(f"  {key}: {val}")