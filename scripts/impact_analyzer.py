"""
Change Impact Analyzer
Analyzes what breaks if you change a class, service, or entity
"""

import os
import json
from typing import Dict, List, Set

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")


def load_registry(name: str) -> Dict:
    """Load a registry file"""
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return {}
    with open(path, 'r') as f:
        return json.load(f)


def analyze_class_impact(class_name: str, service_name: str = None) -> Dict:
    """Analyze impact of changing a specific class"""
    impact = {
        "class": class_name,
        "service": service_name,
        "affected_services": set(),
        "affected_classes": [],
        "affected_tables": [],
        "affected_topics": [],
        "risks": []
    }

    # Load manifest
    manifest = load_registry("project-manifest.json")

    # Find which service contains this class
    if not service_name:
        for svc_name, svc_info in manifest.get("services", {}).items():
            controllers = svc_info.get("controllers", [])
            services = svc_info.get("service_classes", [])

            all_classes = []
            if isinstance(services, list):
                for s in services:
                    name = s["name"] if isinstance(s, dict) else s
                    all_classes.append(name)
            all_classes.extend(controllers)

            if class_name in all_classes:
                service_name = svc_name
                break

    if not service_name:
        return {"error": f"Class {class_name} not found"}

    impact["service"] = service_name

    # 1. Check Feign callers (who calls this service)
    feign_registry = load_registry("feign_registry.json")
    call_graph = feign_registry.get("call_graph", {})

    if service_name in call_graph:
        for caller_info in call_graph[service_name].get("called_by", []):
            impact["affected_services"].add(caller_info)
            impact["risks"].append(f"Breaking change for {caller_info} callers")

    # 2. Check database table impact
    schema_registry = load_registry("schema_registry.json")
    entities = schema_registry.get("entities", {})

    if class_name in entities:
        entity = entities[class_name]
        table = entity.get("table")

        if table:
            impact["affected_tables"].append(table)
            impact["risks"].append(f"Database table {table} will be affected")

        # Check relationships
        for rel in entity.get("relationships", []):
            target = rel.get("target_entity")
            if target:
                impact["affected_classes"].append(target)

    # 3. Check Kafka topics
    kafka_registry = load_registry("kafka_registry.json")
    svc_kafka = kafka_registry.get("services", {}).get(service_name, {})

    for topic in svc_kafka.get("produces", []):
        impact["affected_topics"].append(topic)
        consumers = kafka_registry.get("topics", {}).get(topic, {}).get("consumers", [])
        for consumer in consumers:
            impact["affected_services"].add(consumer)

    for topic in svc_kafka.get("consumes", []):
        impact["affected_topics"].append(topic)
        producers = kafka_registry.get("topics", {}).get(topic, {}).get("producers", [])
        for producer in producers:
            impact["affected_services"].add(producer)

    # 4. Check dependencies
    dependencies = manifest.get("services", {}).get(service_name, {}).get("depends_on", [])
    impact["affected_services"].update(dependencies)

    # Convert sets to lists
    impact["affected_services"] = sorted(list(impact["affected_services"]))
    impact["risks"] = sorted(list(set(impact["risks"])))

    return impact


def analyze_service_impact(service_name: str) -> Dict:
    """Analyze impact of changing an entire service"""
    manifest = load_registry("project-manifest.json")

    if service_name not in manifest.get("services", {}):
        return {"error": f"Service {service_name} not found"}

    service_info = manifest["services"][service_name]

    impact = {
        "service": service_name,
        "affected_services": set(),
        "api_endpoints": service_info.get("api_endpoints", []),
        "entities": [],
        "kafka_topics": set(),
        "risks": []
    }

    # Get entities
    for entity in service_info.get("entities", []):
        entity_name = entity.get("class", "")
        if entity_name:
            impact["entities"].append(entity_name)

    # Get Kafka topics
    kafka_registry = load_registry("kafka_registry.json")
    svc_kafka = kafka_registry.get("services", {}).get(service_name, {})

    impact["kafka_topics"] = set(svc_kafka.get("produces", []) + svc_kafka.get("consumes", []))

    # Check callers via Feign
    feign_registry = load_registry("feign_registry.json")
    call_graph = feign_registry.get("call_graph", {})

    if service_name in call_graph:
        for caller_info in call_graph[service_name].get("called_by", []):
            impact["affected_services"].add(caller_info)

    # Check dependents
    for svc_name, svc_info in manifest.get("services", {}).items():
        if service_name in svc_info.get("depends_on", []):
            impact["affected_services"].add(svc_name)

    impact["affected_services"] = sorted(list(impact["affected_services"]))
    impact["kafka_topics"] = sorted(list(impact["kafka_topics"]))

    # Generate risk summary
    if impact["affected_services"]:
        impact["risks"].append(f"Affects {len(impact['affected_services'])} other services")

    if impact["kafka_topics"]:
        impact["risks"].append(f"Impacts {len(impact['kafka_topics'])} Kafka topics")

    if impact["entities"]:
        impact["risks"].append(f"Contains {len(impact['entities'])} database entities")

    return impact


if __name__ == "__main__":
    # Test with a service
    result = analyze_service_impact("order-service")
    print(json.dumps(result, indent=2))
