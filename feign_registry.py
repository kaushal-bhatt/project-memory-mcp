"""
Feign Client Registry
Tracks all inter-service Feign clients and their endpoints

Fixed in v1.1:
- Interface methods: no body, optional access modifier (Feign clients are interfaces)
- Accepts value="..." in addition to name="..."
- Accepts property placeholders in name/url
- Includes all detected @FeignClient even without methods
- Also scans shared libs for Feign clients
- Also detects @RequestMapping on methods

v2.0 (AST):
- Extraction is now tree-sitter/AST based (java_ast.py) instead of a
  hand-rolled nested-paren regex for @FeignClient(...) and two separate
  regex passes for interface-style (;) vs body-style ({}) methods. AST
  sees every method_declaration once regardless of body presence, so
  there's no more need for two passes + a dedup-by-name step between them.
"""

import os
from pathlib import Path
from typing import Dict, List

import java_ast

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")
FEIGN_REGISTRY_FILE = os.path.join(DATA_DIR, "feign_registry.json")

_MAPPING_TO_HTTP = (
    ("GetMapping", "GET"),
    ("PostMapping", "POST"),
    ("PutMapping", "PUT"),
    ("DeleteMapping", "DELETE"),
    ("PatchMapping", "PATCH"),
)


def _method_http_mapping(m: "java_ast.MethodInfo"):
    """Return (http_method, path) if this method has a mapping annotation, else None."""
    for ann_name, http_method in _MAPPING_TO_HTTP:
        ann = m.annotation(ann_name)
        if ann is not None:
            path = ann.args.get("value") or ann.args.get("_positional") or ""
            return http_method, path

    req_ann = m.annotation("RequestMapping")
    if req_ann is not None:
        method_arg = req_ann.args.get("method")
        if isinstance(method_arg, str) and "RequestMethod." in method_arg:
            http_method = method_arg.split("RequestMethod.")[-1].strip()
        else:
            http_method = "GET"
        path = req_ann.args.get("value") or req_ann.args.get("_positional") or ""
        return http_method, path

    return None


def extract_feign_clients(service_path: str, service_name: str) -> List[Dict]:
    """Extract Feign client definitions from a service"""
    clients = []
    java_files = list(Path(service_path).rglob("*.java"))
    java_files = [f for f in java_files if "/build/" not in str(f)]

    for java_file in java_files:
        try:
            pf = java_ast.parse_file(java_file)
            if pf is None:
                continue
            class_name = java_file.stem

            feign_ann = pf.class_annotation("FeignClient")
            if feign_ann is None:
                continue

            # name = "..." / value = "..." (equivalent in @FeignClient) / bare positional
            target_service = (
                feign_ann.args.get("name")
                or feign_ann.args.get("value")
                or feign_ann.args.get("_positional")
                or class_name
            )
            url = feign_ann.args.get("url")

            # Extract class-level @RequestMapping path
            class_path = ""
            class_mapping = pf.class_annotation("RequestMapping")
            if class_mapping:
                class_path = class_mapping.args.get("value") or class_mapping.args.get("_positional") or ""

            # Extract methods — Feign clients are INTERFACES, but AST handles
            # interface methods (no body) and default/body methods uniformly.
            methods = []
            for m in pf.methods:
                mapping = _method_http_mapping(m)
                if mapping is None:
                    continue
                http_method, path = mapping
                full_path = class_path + path
                methods.append({
                    "http_method": http_method,
                    "path": full_path,
                    "method_name": m.name,
                    "return_type": m.return_type,
                    "signature": m.signature()
                })

            # Always include detected Feign clients
            clients.append({
                "class_name": class_name,
                "target_service": target_service,
                "url": url,
                "methods": methods,
                "methods_count": len(methods),
                "file_path": str(java_file).replace(PROJECT_ROOT, "")
            })

        except Exception as e:
            print(f"  Warning: Error processing {java_file.name}: {e}")

    return clients


def build_feign_registry(manifest: dict) -> Dict:
    """Build complete Feign client registry for all services"""
    registry = {
        "_meta": {
            "generated_by": "feign-registry",
            "project_root": PROJECT_ROOT,
            "version": "1.1"
        },
        "services": {}
    }

    services = manifest.get("services", {})

    # Scan services
    for svc_name, svc_info in services.items():
        service_path = os.path.join(PROJECT_ROOT, svc_info["path"])

        if not os.path.exists(service_path):
            continue

        clients = extract_feign_clients(service_path, svc_name)

        if clients:
            registry["services"][svc_name] = {
                "feign_clients": clients,
                "calls_count": len(clients)
            }

    # Also scan libs (some Feign clients live in shared libs)
    libs = manifest.get("libs", {})
    for lib_name, lib_info in libs.items():
        lib_path = os.path.join(PROJECT_ROOT, lib_info["path"])

        if not os.path.exists(lib_path):
            continue

        clients = extract_feign_clients(lib_path, f"lib/{lib_name}")

        if clients:
            registry["services"][f"lib/{lib_name}"] = {
                "feign_clients": clients,
                "calls_count": len(clients)
            }

    # Build reverse index: who is called by whom
    registry["call_graph"] = build_call_graph(registry)

    return registry


def build_call_graph(registry: dict) -> Dict:
    """Build a call graph showing which services call which"""
    call_graph = {}

    for caller, data in registry.get("services", {}).items():
        for client in data.get("feign_clients", []):
            target = client["target_service"]

            if target not in call_graph:
                call_graph[target] = {"called_by": [], "clients": []}

            if caller not in call_graph[target]["called_by"]:
                call_graph[target]["called_by"].append(caller)

            call_graph[target]["clients"].append({
                "service": caller,
                "client_class": client["class_name"],
                "methods_count": len(client["methods"])
            })

    return call_graph


def get_feign_summary() -> Dict:
    """Get summary of all Feign clients"""
    import json

    registry_path = FEIGN_REGISTRY_FILE
    if not os.path.exists(registry_path):
        return {"error": "Feign registry not found. Run build_feign_registry first"}

    with open(registry_path, 'r') as f:
        registry = json.load(f)

    summary = {
        "total_services_with_feign": len(registry.get("services", {})),
        "total_feign_clients": sum(
            len(s.get("feign_clients", []))
            for s in registry.get("services", {}).values()
        ),
        "call_graph": registry.get("call_graph", {})
    }

    return summary


if __name__ == "__main__":
    import json

    # Load manifest
    manifest_path = os.path.join(DATA_DIR, "project-manifest.json")
    with open(manifest_path, 'r') as f:
        manifest = json.load(f)

    print("=== Building Feign Client Registry (v1.1) ===")
    registry = build_feign_registry(manifest)

    # Save registry
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(FEIGN_REGISTRY_FILE, 'w') as f:
        json.dump(registry, f, indent=2)

    total_clients = sum(len(s["feign_clients"]) for s in registry.get("services", {}).values())
    total_methods = sum(
        len(m)
        for s in registry.get("services", {}).values()
        for c in s["feign_clients"]
        for m in [c["methods"]]
    )

    print(f"\n✅ Feign registry written to {FEIGN_REGISTRY_FILE}")
    print(f"   Total Feign clients: {total_clients}")
    print(f"   Total methods: {total_methods}")
    print(f"   Services with Feign: {len(registry.get('services', {}))}")

    for svc, data in registry.get("services", {}).items():
        print(f"\n  {svc}:")
        for client in data["feign_clients"]:
            print(f"    → {client['target_service']}: {client['class_name']} ({len(client['methods'])} methods)")
            for method in client.get("methods", [])[:3]:
                print(f"       {method['http_method']} {method['path']} → {method['method_name']}()")
            if len(client.get("methods", [])) > 3:
                print(f"       ... and {len(client['methods']) - 3} more methods")

    if total_clients == 0:
        print("\n  ⚠️  WARNING: No Feign clients found!")

    # Print call graph
    print(f"\n  Call graph ({len(registry.get('call_graph', {}))} targets):")
    for target, info in registry.get("call_graph", {}).items():
        callers = ", ".join(info["called_by"])
        print(f"    {target} ← called by: {callers}")