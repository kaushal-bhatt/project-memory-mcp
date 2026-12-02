"""
Project Memory MCP Server — v3.0 (Consolidated)

11 tools instead of 27+:
  1. get_project_manifest()        — Full project overview (start here)
  2. get_service_detail(name)      — Everything about a service in one call
  3. get_library_summary(name)     — Library details
  4. search(query)                 — Unified search: keywords, annotations, classes, endpoints
  5. get_entity_schema(name)       — Database entity/table details
  6. list_all_endpoints()          — All API routes across all services
  7. trace_endpoint(endpoint)      — NEW: Full call chain for an endpoint
  8. analyze_impact(name)          — What breaks if you change a class or service
  9. read_source_file(svc, class)  — Read actual Java source code
 10. recall_solution(problem)      — Find previous solutions
 11. save_solution(...)            — Save a solution for future reference
"""

import env_defaults  # noqa: F401  (must be first: sets PROJECT_ROOT / MEMORY_DATA_DIR defaults)
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from mcp.server.fastmcp import FastMCP

# Initialize MCP server. host/port only matter for the SSE transport; the
# default host is loopback-only, Docker sets MCP_HOST=0.0.0.0 explicitly.
mcp = FastMCP(
    "project-memory",
    host=os.environ.get("MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("MCP_PORT", "8080")),
)

DATA_DIR = os.environ["MEMORY_DATA_DIR"]
PROJECT_ROOT = os.environ["PROJECT_ROOT"]

_MANIFEST_FILE = "project-manifest.json"
_INDEX_TIMEOUT_SECONDS = 600


def _ensure_indexed():
    """Build the index once if this project has none yet (first run).

    The indexer's progress output goes to stderr: with the stdio transport,
    stdout carries the MCP protocol and must stay clean.
    """
    if os.path.exists(os.path.join(DATA_DIR, _MANIFEST_FILE)):
        return
    indexer = os.path.join(os.path.dirname(os.path.abspath(__file__)), "manifest_indexer.py")
    print(f"[project-memory] no index in {DATA_DIR}; indexing {PROJECT_ROOT} (first run)", file=sys.stderr)
    subprocess.run(
        [sys.executable, indexer],
        env=os.environ.copy(),
        stdout=sys.stderr,
        stderr=sys.stderr,
        timeout=_INDEX_TIMEOUT_SECONDS,
        check=True,
    )


def _load_manifest():
    _ensure_indexed()
    path = os.path.join(DATA_DIR, _MANIFEST_FILE)
    with open(path, "r") as f:
        return json.load(f)


def _load_registry(name: str) -> dict:
    """Load a registry JSON file, return empty dict if missing"""
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return {}
    with open(path, 'r') as f:
        return json.load(f)


# Import optional modules
try:
    from semantic_search import search_code_by_meaning
    SEMANTIC_SEARCH_AVAILABLE = True
except ImportError:
    SEMANTIC_SEARCH_AVAILABLE = False

try:
    from conversation_memory import ConversationMemory, initialize_default_patterns, initialize_common_solutions
    CONVERSATION_MEMORY_AVAILABLE = True
    try:
        conv_memory = initialize_default_patterns()
        conv_memory = initialize_common_solutions()
    except Exception:
        conv_memory = ConversationMemory()
except ImportError:
    CONVERSATION_MEMORY_AVAILABLE = False
    conv_memory = None

try:
    from flow_tracer import trace_endpoint_flow
    FLOW_TRACER_AVAILABLE = True
except ImportError:
    FLOW_TRACER_AVAILABLE = False


# ============================================================
# 1. PROJECT MANIFEST — Start every conversation here
# ============================================================
@mcp.tool()
def get_project_manifest() -> str:
    """
    Returns the complete project manifest: all services, libraries,
    tech stack, and key business flows. Call this FIRST in every
    new conversation to understand the project structure.
    No parameters needed.
    """
    manifest = _load_manifest()

    overview = {
        "project": manifest["project"],
        "services": {},
        "libs": {},
        "key_flows": manifest.get("key_flows", [])
    }

    for svc_name, svc_info in manifest["services"].items():
        overview["services"][svc_name] = {
            "purpose": svc_info["purpose"],
            "size": svc_info["size"],
            "controllers_count": len(svc_info.get("controllers", [])),
            "endpoints_count": len(svc_info.get("api_endpoints", [])),
            "entities_count": len(svc_info.get("entities", [])),
            "depends_on": svc_info.get("depends_on", [])
        }

    for lib_name, lib_info in manifest["libs"].items():
        overview["libs"][lib_name] = {
            "java_files": lib_info["java_files"],
            "lines_of_code": lib_info["lines_of_code"]
        }

    return json.dumps(overview)


# ============================================================
# 2. SERVICE DETAIL — Everything about a service in one call
# ============================================================
@mcp.tool()
def get_service_detail(service_name: str) -> str:
    """
    Returns EVERYTHING about a specific service in one call:
    controllers, endpoints, entities, service classes, Kafka topics,
    Feign clients, dependencies, test coverage, and configuration.

    Use service names from get_project_manifest().

    Args:
        service_name: Service name, e.g. 'order-service'. Partial match OK.
    """
    manifest = _load_manifest()

    # Fuzzy match service name
    if service_name not in manifest["services"]:
        matches = [s for s in manifest["services"] if service_name.lower() in s.lower()]
        if matches:
            service_name = matches[0]
        else:
            available = list(manifest["services"].keys())
            return json.dumps({
                "error": f"Service '{service_name}' not found",
                "available_services": available
            })

    svc_info = manifest["services"][service_name]

    # Start with manifest data
    result = {
        "service": service_name,
        "purpose": svc_info.get("purpose", ""),
        "path": svc_info.get("path", ""),
        "size": svc_info.get("size", {}),
        "controllers": svc_info.get("controllers", []),
        "api_endpoints": svc_info.get("api_endpoints", []),
        "entities": svc_info.get("entities", []),
        "repositories": svc_info.get("repositories", []),
        "service_classes": svc_info.get("service_classes", []),
        "depends_on": svc_info.get("depends_on", []),
    }

    # Enrich with Kafka topics
    kafka_reg = _load_registry("kafka_registry.json")
    svc_kafka = kafka_reg.get("services", {}).get(service_name, {})
    result["kafka"] = {
        "produces": svc_kafka.get("produces", []),
        "consumes": svc_kafka.get("consumes", [])
    }

    # Enrich with Feign clients (outbound calls)
    feign_reg = _load_registry("feign_registry.json")
    svc_feign = feign_reg.get("services", {}).get(service_name, {})
    result["feign_clients"] = svc_feign.get("feign_clients", [])

    # Who calls this service via Feign
    call_graph = feign_reg.get("call_graph", {})
    callers = []
    for target, info in call_graph.items():
        if service_name in target or target in service_name:
            callers.extend(info.get("called_by", []))
    result["called_by"] = sorted(set(callers))

    # What depends on this service (from manifest)
    dependents = []
    for other_name, other_info in manifest["services"].items():
        if service_name in other_info.get("depends_on", []):
            dependents.append(other_name)
    result["dependents"] = dependents

    # Enrich with test coverage
    coverage = _load_registry("test_coverage.json")
    svc_coverage = coverage.get("services", {}).get(service_name, {})
    if svc_coverage:
        result["test_coverage"] = {
            "test_files": svc_coverage.get("test_files", 0),
            "test_methods": svc_coverage.get("test_methods", 0),
            "coverage_percent": svc_coverage.get("coverage_percent", 0),
            "untested_classes": svc_coverage.get("untested_classes", [])
        }

    # Enrich with config
    config_reg = _load_registry("config_registry.json")
    svc_config = config_reg.get("services", {}).get(service_name, {})
    if svc_config:
        result["config"] = {
            "properties_classes": svc_config.get("properties_classes", []),
            "has_application_yml": bool(svc_config.get("application_yml", {}))
        }

    return json.dumps(result)


# ============================================================
# 3. LIBRARY SUMMARY
# ============================================================
@mcp.tool()
def get_library_summary(library_name: str) -> str:
    """
    Returns detailed information about a shared library.
    Use library names from get_project_manifest().

    Args:
        library_name: Library name, e.g. 'common-lib'. Partial match OK.
    """
    manifest = _load_manifest()

    if library_name not in manifest["libs"]:
        matches = [l for l in manifest["libs"] if library_name.lower() in l.lower()]
        if matches:
            library_name = matches[0]
        else:
            available = list(manifest["libs"].keys())
            return json.dumps({
                "error": f"Library '{library_name}' not found",
                "available_libraries": available
            })

    return json.dumps(manifest["libs"][library_name])


# ============================================================
# 4. UNIFIED SEARCH — keywords, annotations, classes, endpoints
# ============================================================
@mcp.tool()
def search(query: str) -> str:
    """
    Unified search across the entire codebase. Searches through:
    - Service and library names
    - Class names (controllers, services, repositories)
    - API endpoints
    - Entity and table names
    - Package names
    - Annotations (if query matches like 'KafkaListener', 'Transactional')
    - Semantic meaning (if available)

    Args:
        query: What to search for. Examples:
               'withdrawal' — finds withdrawal-related code
               'KafkaListener' — finds all Kafka consumers
               'POST /api/v1/trades' — finds trade endpoints
               'wallet balance' — finds wallet balance logic
    """
    manifest = _load_manifest()
    query_lower = query.lower()
    query_terms = query_lower.split()

    results = {
        "query": query,
        "services": [],
        "endpoints": [],
        "entities": [],
        "classes": [],
        "packages": [],
        "annotations": []
    }

    # Check if query looks like an annotation name (PascalCase, no spaces)
    is_annotation_query = (
        len(query_terms) == 1
        and query[0].isupper()
        and not any(c in query for c in ' /-')
    )

    for svc_name, svc_info in manifest["services"].items():
        # Match service name/purpose
        if any(t in svc_name.lower() for t in query_terms) or \
           any(t in svc_info.get("purpose", "").lower() for t in query_terms):
            results["services"].append({
                "service": svc_name,
                "purpose": svc_info["purpose"]
            })

        # Match endpoints
        for ep in svc_info.get("api_endpoints", []):
            if any(t in ep.lower() for t in query_terms):
                results["endpoints"].append({
                    "service": svc_name,
                    "endpoint": ep
                })

        # Match entities
        for ent in svc_info.get("entities", []):
            cls = ent.get("class", "")
            tbl = ent.get("table", "")
            if any(t in cls.lower() for t in query_terms) or \
               any(t in tbl.lower() for t in query_terms):
                results["entities"].append({
                    "service": svc_name,
                    "class": cls,
                    "table": tbl
                })

        # Match classes (controllers, services, repositories)
        for cls_list_key in ["service_classes", "controllers", "repositories"]:
            for cls in svc_info.get(cls_list_key, []):
                cls_name = cls.get("name", "") if isinstance(cls, dict) else cls
                if any(t in cls_name.lower() for t in query_terms):
                    results["classes"].append({
                        "service": svc_name,
                        "class": cls_name,
                        "type": cls_list_key.replace("_", " ")
                    })

        # Match packages
        for pkg in svc_info.get("packages", {}):
            if any(t in pkg.lower() for t in query_terms):
                results["packages"].append({
                    "service": svc_name,
                    "package": pkg,
                    "file_count": svc_info["packages"][pkg]
                })

        # Match annotations (if query looks like an annotation)
        if is_annotation_query:
            annotations = svc_info.get("enhanced_metadata", {}).get("annotations", [])
            if query in annotations:
                results["annotations"].append({
                    "service": svc_name,
                    "annotation": query,
                    "matching_classes": [
                        cls["name"] if isinstance(cls, dict) else cls
                        for cls in svc_info.get("service_classes", [])
                    ]
                })

    # Search libraries
    for lib_name, lib_info in manifest["libs"].items():
        if any(t in lib_name.lower() for t in query_terms):
            results["classes"].append({
                "service": f"lib/{lib_name}",
                "class": lib_name,
                "type": "library"
            })
        for cls in lib_info.get("key_classes", []):
            if any(t in cls.lower() for t in query_terms):
                results["classes"].append({
                    "service": f"lib/{lib_name}",
                    "class": cls,
                    "type": "library class"
                })

    # Add semantic search results if available
    if SEMANTIC_SEARCH_AVAILABLE and len(query_terms) > 1:
        try:
            semantic_results = search_code_by_meaning(query, 5)
            if semantic_results:
                results["semantic_matches"] = [
                    {
                        "class": r.get("class_name", ""),
                        "service": r.get("service", ""),
                        "score": round(r.get("similarity_score", 0), 2)
                    }
                    for r in semantic_results
                ]
        except Exception:
            pass

    # Count total
    total = sum(len(v) for k, v in results.items() if isinstance(v, list))
    results["total_matches"] = total

    return json.dumps(results, indent=2)


# ============================================================
# 5. ENTITY SCHEMA — Database table details
# ============================================================
@mcp.tool()
def get_entity_schema(entity_name: str) -> str:
    """
    Get database schema for an entity: table name, columns with types,
    relationships, indexes, and which service owns it.

    Args:
        entity_name: Entity class name, e.g. 'OrderEntity', 'UserEntity'.
                     Partial match OK.
    """
    registry = _load_registry("schema_registry.json")
    entities = registry.get("entities", {})

    if not entities:
        return json.dumps({"error": "Schema registry not found. Run indexer first."})

    # Try exact match
    if entity_name in entities:
        return json.dumps(entities[entity_name])

    # Try partial match
    for ent_name, ent_data in entities.items():
        if entity_name.lower() in ent_name.lower():
            result = dict(ent_data)
            result["matched_entity"] = ent_name
            return json.dumps(result)

    return json.dumps({
        "error": f"Entity '{entity_name}' not found",
        "available": [name for name in list(entities.keys())[:20]]
    })


# ============================================================
# 6. LIST ALL ENDPOINTS
# ============================================================
@mcp.tool()
def list_all_endpoints() -> str:
    """
    Returns all API endpoints across all services.
    Useful for finding which service handles a specific route.
    """
    manifest = _load_manifest()
    endpoints = {}

    for svc_name, svc_info in manifest["services"].items():
        eps = svc_info.get("api_endpoints", [])
        if eps:
            endpoints[svc_name] = eps

    return json.dumps(endpoints)


# ============================================================
# 7. TRACE ENDPOINT — Full call chain
# ============================================================
@mcp.tool()
def trace_endpoint(endpoint: str, http_method: str = "") -> str:
    """
    Trace the FULL call chain for an API endpoint:
    Controller → Service → Repository → DB Table → Kafka Topic → Downstream Consumer

    This is the most powerful tool for understanding what happens when an
    API endpoint is called.

    Args:
        endpoint: Path or partial path, e.g. '/api/v1/orders' or 'orders/create'
        http_method: Optional: 'GET', 'POST', 'PUT', 'DELETE'

    Examples:
        trace_endpoint("/api/v1/orders/create", "POST")
        trace_endpoint("trades")
        trace_endpoint("withdrawal")
    """
    if not FLOW_TRACER_AVAILABLE:
        return json.dumps({"error": "Flow tracer module not available"})

    result = trace_endpoint_flow(endpoint, http_method if http_method else None)
    return json.dumps(result, indent=2)


# ============================================================
# 8. ANALYZE IMPACT — What breaks if you change something
# ============================================================
@mcp.tool()
def analyze_impact(name: str) -> str:
    """
    Analyze what breaks if you change a class or service.
    Shows affected services, classes, tables, Kafka topics, and risks.
    Automatically detects whether the name is a class or service.

    Args:
        name: Class name (e.g. 'OrderController') or
              service name (e.g. 'order-service')
    """
    manifest = _load_manifest()

    # Detect if it's a service name
    is_service = name in manifest.get("services", {})
    if not is_service:
        is_service = any(name.lower() in s.lower() for s in manifest.get("services", {}))

    try:
        from impact_analyzer import analyze_class_impact, analyze_service_impact

        if is_service:
            # Resolve fuzzy service name
            svc_name = name
            if name not in manifest["services"]:
                matches = [s for s in manifest["services"] if name.lower() in s.lower()]
                if matches:
                    svc_name = matches[0]

            result = analyze_service_impact(svc_name)

            # Enrich with Feign callers
            feign_reg = _load_registry("feign_registry.json")
            call_graph = feign_reg.get("call_graph", {})
            feign_callers = []
            for target, info in call_graph.items():
                if svc_name in target or target in svc_name:
                    feign_callers.extend(info.get("called_by", []))
            if feign_callers:
                result["feign_callers"] = sorted(set(feign_callers))

        else:
            result = analyze_class_impact(name)

        # Convert sets to lists for JSON serialization
        for key, value in result.items():
            if isinstance(value, set):
                result[key] = sorted(list(value))

        return json.dumps(result, indent=2)

    except ImportError:
        return json.dumps({"error": "Impact analyzer not available"})
    except Exception as e:
        return json.dumps({"error": str(e)})


# ============================================================
# 9. READ SOURCE FILE — Actual Java code
# ============================================================
@mcp.tool()
def read_source_file(service_name: str, class_name: str) -> str:
    """
    Read the actual Java source code of a class. Use when you need to
    see implementation details.

    Args:
        service_name: Service or lib name, e.g. 'order-service' or 'common-lib'
        class_name: Java class name without .java, e.g. 'OrderService'
    """
    if service_name.endswith("-lib"):
        base = os.path.join(PROJECT_ROOT, "lib", service_name)
    else:
        base = os.path.join(PROJECT_ROOT, "services", service_name)

    if not os.path.exists(base):
        return json.dumps({"error": f"Path not found: {base}"})

    target = f"{class_name}.java"
    matches = list(Path(base).rglob(target))
    matches = [m for m in matches if "/build/" not in str(m)]

    if not matches:
        all_java = list(Path(base).rglob("*.java"))
        all_java = [f for f in all_java if "/build/" not in str(f)]
        fuzzy = [f for f in all_java if class_name.lower() in f.stem.lower()]
        if fuzzy:
            matches = fuzzy[:3]
        else:
            return json.dumps({
                "error": f"Class '{class_name}' not found in {service_name}",
                "available_files_sample": [f.stem for f in all_java[:20]]
            })

    result = []
    for match in matches[:3]:
        try:
            content = match.read_text(errors="ignore")
            lines = content.split("\n")
            truncated = len(lines) > 500
            if truncated:
                content = "\n".join(lines[:500]) + f"\n\n... [TRUNCATED - {len(lines)} total lines]"
            result.append({
                "file": str(match).replace(PROJECT_ROOT, ""),
                "lines": len(lines),
                "truncated": truncated,
                "content": content
            })
        except Exception as e:
            result.append({"file": str(match), "error": str(e)})

    return json.dumps(result, indent=2)


# ============================================================
# 10. RECALL SOLUTION — Find previous solutions
# ============================================================
@mcp.tool()
def recall_solution(problem: str) -> str:
    """
    Find previous solutions to similar problems from conversation history.

    Args:
        problem: Description of the problem, e.g. 'how to add kafka consumer'
    """
    if not CONVERSATION_MEMORY_AVAILABLE or not conv_memory:
        return json.dumps({"error": "Conversation memory not available"})

    solutions = conv_memory.find_solution(problem, top_k=5)
    return json.dumps({
        "problem": problem,
        "solutions_found": len(solutions),
        "solutions": solutions
    })


# ============================================================
# 11. SAVE SOLUTION — Remember for future reference
# ============================================================
@mcp.tool()
def save_solution(problem: str, solution: str, context: str = "", tags: list = None) -> str:
    """
    Save a solution for future reference. Use when you solve a problem
    that might come up again.

    Args:
        problem: What was the problem
        solution: What solved it
        context: Additional context (service name, file, etc.)
        tags: List of tags, e.g. ['kafka', 'consumer']
    """
    if not CONVERSATION_MEMORY_AVAILABLE or not conv_memory:
        return json.dumps({"error": "Conversation memory not available"})

    entry = conv_memory.add_solution(problem, solution, context, tags or [])
    return json.dumps({"status": "saved", "entry": entry})


# ============================================================
# TRANSPORT DETECTION & STARTUP
# ============================================================
def detect_transport():
    """Detect whether to use SSE or stdio transport"""
    transport = os.environ.get("MCP_TRANSPORT", "").lower()
    if transport in ("sse", "stdio"):
        return transport

    import sys
    if sys.stdin.isatty():
        return "stdio"
    else:
        return "sse"


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)

    transport = detect_transport()
    logger.info(f"=== Project Memory MCP Server v3.0 ===")
    logger.info(f"Transport: {transport}")
    logger.info(f"Data directory: {DATA_DIR}")
    logger.info(f"Project root: {PROJECT_ROOT}")

    if hasattr(mcp, '_tools'):
        logger.info(f"=== MCP Tools ({len(mcp._tools)}) ===")
        for name in mcp._tools.keys():
            logger.info(f"  - {name}")

    mcp.run(transport=transport)