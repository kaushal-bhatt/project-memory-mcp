import env_defaults  # noqa: F401  (must be first: sets PROJECT_ROOT / MEMORY_DATA_DIR defaults)
import os
import json
from pathlib import Path
from datetime import datetime

import java_ast
import kafka_registry

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
OUTPUT_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")

def find_services(root):
    """Find all microservices from build.gradle.kts files under /services/"""
    services = {}
    services_dir = os.path.join(root, "services")
    if not os.path.exists(services_dir):
        return services

    for entry in sorted(os.listdir(services_dir)):
        service_path = os.path.join(services_dir, entry)
        if os.path.isdir(service_path) and os.path.exists(os.path.join(service_path, "build.gradle.kts")):
            services[entry] = {
                "path": f"services/{entry}",
                "purpose": "",
                "java_files": 0,
                "lines_of_code": 0,
                "packages": {},
                "controllers": [],
                "api_endpoints": [],
                "kafka_topics": {"produces": [], "consumes": []},
                "entities": [],
                "repositories": [],
                "services_classes": [],
                "dependencies": []
            }
    return services

def find_libs(root):
    """Find all shared libraries from build.gradle.kts files under /lib/"""
    libs = {}
    lib_dir = os.path.join(root, "lib")
    if not os.path.exists(lib_dir):
        return libs

    for entry in sorted(os.listdir(lib_dir)):
        lib_path = os.path.join(lib_dir, entry)
        if os.path.isdir(lib_path) and os.path.exists(os.path.join(lib_path, "build.gradle.kts")):
            java_files = list(Path(lib_path).rglob("*.java"))
            java_files = [f for f in java_files if "/build/" not in str(f)]
            loc = 0
            for f in java_files:
                try:
                    loc += sum(1 for line in open(f, "r", errors="ignore"))
                except:
                    pass
            libs[entry] = {
                "path": f"lib/{entry}",
                "java_files": len(java_files),
                "lines_of_code": loc,
                "key_classes": []
            }
            # Extract class names
            for f in java_files:
                name = f.stem
                if not name.startswith("Test") and "test" not in str(f).lower().split("src/")[-1:][0][:5]:
                    libs[entry]["key_classes"].append(name)
    return libs

_MAPPING_ANNOTATIONS = (
    ("GetMapping", "GET"),
    ("PostMapping", "POST"),
    ("PutMapping", "PUT"),
    ("DeleteMapping", "DELETE"),
    ("PatchMapping", "PATCH"),
)


def scan_java_files(root, service_name, service_info):
    """Scan all Java files in a service and extract metadata (AST-based)"""
    service_path = os.path.join(root, service_info["path"])
    java_files = list(Path(service_path).rglob("*.java"))
    java_files = [f for f in java_files if "/build/" not in str(f)]

    service_info["java_files"] = len(java_files)

    # Same yml resolution kafka_registry.py's own pass uses, so the two
    # never disagree on the same ${...} placeholder once unioned together.
    yml_topics = kafka_registry._load_yml_topics(service_path)

    for java_file in java_files:
        try:
            pf = java_ast.parse_file(java_file)
            if pf is None:
                continue
            content = pf.source.decode("utf-8", errors="ignore")
            lines = content.split("\n")
            service_info["lines_of_code"] += len(lines)

            # Extract package
            if pf.package:
                service_info["packages"][pf.package] = service_info["packages"].get(pf.package, 0) + 1

            class_name = java_file.stem

            # Detect controllers and extract endpoints
            if pf.has_class_annotation("RestController") or pf.has_class_annotation("Controller"):
                service_info["controllers"].append(class_name)

                # Extract class-level RequestMapping
                class_mapping = ""
                req_mapping = pf.class_annotation("RequestMapping")
                if req_mapping:
                    class_mapping = req_mapping.args.get("value") or req_mapping.args.get("_positional") or ""

                # Extract method-level mappings
                for m in pf.methods:
                    for ann_name, http_method in _MAPPING_ANNOTATIONS:
                        ann = m.annotation(ann_name)
                        if ann is None:
                            continue
                        path = ann.args.get("value") or ann.args.get("_positional") or ""
                        service_info["api_endpoints"].append(f"{http_method} {class_mapping}{path}")

            # Detect entities
            if pf.has_class_annotation("Entity") or pf.has_class_annotation("Table"):
                table_ann = pf.class_annotation("Table")
                table_name = table_ann.args.get("name", "") if table_ann else ""
                service_info["entities"].append({
                    "class": class_name,
                    "table": table_name or ""
                })

            # Detect repositories
            if "Repository" in class_name and (pf.extends_list or pf.implements):
                service_info["repositories"].append(class_name)

            # Detect service classes
            if pf.has_class_annotation("Service"):
                service_info["services_classes"].append({
                    "name": class_name,
                    "business_logic": detect_business_logic(content, class_name),
                    "complexity": calculate_complexity(content),
                    "methods": [
                        {"name": m.name, "parameters": m.params_str(), "signature": m.signature()}
                        for m in pf.methods
                    ][:10]  # Limit to 10 methods
                })

            # Enhanced metadata for this file
            enhanced = extract_enhanced_metadata(pf, content)

            # Collect unique annotations across the service
            if "all_annotations" not in service_info:
                service_info["all_annotations"] = []
            service_info["all_annotations"].extend(enhanced["annotations"])

            # Collect design patterns
            if "design_patterns" not in service_info:
                service_info["design_patterns"] = []
            service_info["design_patterns"].extend(enhanced["design_patterns"])

            # Detect Kafka topics - shares the same AST extraction as
            # kafka_registry.py so this summary field and the full registry
            # never diverge (no yml resolution here, same as before).
            kafka_info = kafka_registry.extract_kafka_info_ast(pf, class_name, service_name, yml_topics)
            if kafka_info:
                for topic in kafka_info.get("produces", []):
                    if topic not in service_info["kafka_topics"]["produces"]:
                        service_info["kafka_topics"]["produces"].append(topic)
                for topic in kafka_info.get("consumes", []):
                    if topic not in service_info["kafka_topics"]["consumes"]:
                        service_info["kafka_topics"]["consumes"].append(topic)

        except Exception as e:
            print(f"  Error scanning {java_file}: {e}")

    return service_info

def detect_dependencies(root, services):
    """Detect inter-service dependencies from imports and Feign clients"""
    for svc_name, svc_info in services.items():
        service_path = os.path.join(root, svc_info["path"])
        java_files = list(Path(service_path).rglob("*.java"))
        java_files = [f for f in java_files if "/build/" not in str(f)]

        deps = set()
        for java_file in java_files:
            try:
                # Cache hit: already parsed during scan_java_files() above,
                # so this is an O(1) lookup, not a second file read/parse.
                pf = java_ast.parse_file(java_file)
                if pf is None:
                    continue
                content = pf.source.decode("utf-8", errors="ignore")

                # Check for FeignClient annotations pointing to other services
                feign_ann = pf.class_annotation("FeignClient")
                if feign_ann:
                    target = feign_ann.args.get("name") or feign_ann.args.get("value")
                    if target:
                        deps.add(target)

                # Check for RestTemplate/WebClient calls with service names
                for other_svc in services:
                    if other_svc != svc_name:
                        short = other_svc.replace("-service", "").replace("-", "")
                        if short in content.lower():
                            # Rough heuristic — check if it's in a meaningful context
                            if f"/{other_svc}" in content or f'"{other_svc}"' in content:
                                deps.add(other_svc)
            except:
                pass
        svc_info["dependencies"] = sorted(deps)


def extract_enhanced_metadata(pf, content):
    """Extract additional metadata from a parsed class. Annotation presence
    checks are AST-based (won't false-positive on comments/strings); the
    remaining keyword heuristics (design patterns, error handling shape)
    are unchanged text scans since they aren't annotation lookups."""
    metadata = {
        "annotations": [],
        "design_patterns": [],
        "error_handling": [],
        "validations": [],
        "async_operations": [],
        "caching": [],
        "transactions": []
    }

    # Extract all annotations
    metadata["annotations"] = pf.all_annotation_names()

    # Detect design patterns
    if pf.has_annotation_anywhere("Singleton") or "getInstance()" in content:
        metadata["design_patterns"].append("singleton")
    if "Factory" in content or "Builder" in content:
        if "Factory" in content:
            metadata["design_patterns"].append("factory")
        if "Builder" in content:
            metadata["design_patterns"].append("builder")
    if "Strategy" in content or pf.has_annotation_anywhere("FunctionalInterface"):
        metadata["design_patterns"].append("strategy")
    if pf.has_annotation_anywhere("EventListener") or pf.has_annotation_anywhere("KafkaListener"):
        metadata["design_patterns"].append("observer")
    if "Repository" in content and "extends" in content:
        metadata["design_patterns"].append("repository")

    # Detect error handling
    if pf.has_annotation_anywhere("ControllerAdvice") or pf.has_annotation_anywhere("ExceptionHandler"):
        metadata["error_handling"].append("exception_handler")
    if "try {" in content and "catch" in content:
        metadata["error_handling"].append("try_catch")
    if "throw new" in content:
        metadata["error_handling"].append("throws_exceptions")

    # Detect validation annotations
    validation_annotations = ["NotNull", "NotEmpty", "NotBlank", "Valid",
                              "Pattern", "Email", "Min", "Max", "Size"]
    for ann in validation_annotations:
        if pf.has_annotation_anywhere(ann):
            metadata["validations"].append(f"@{ann}")

    # Detect async operations
    if pf.has_annotation_anywhere("Async"):
        metadata["async_operations"].append("async_method")
    if pf.has_annotation_anywhere("KafkaListener"):
        metadata["async_operations"].append("kafka_consumer")
    if pf.has_annotation_anywhere("Scheduled"):
        metadata["async_operations"].append("scheduled_task")

    # Detect caching
    if pf.has_annotation_anywhere("Cacheable"):
        metadata["caching"].append("cacheable")
    if pf.has_annotation_anywhere("CacheEvict"):
        metadata["caching"].append("cache_evict")
    if pf.has_annotation_anywhere("CachePut"):
        metadata["caching"].append("cache_put")

    # Detect transactions
    if pf.has_annotation_anywhere("Transactional"):
        metadata["transactions"].append("transactional")

    return metadata


def detect_business_logic(content, class_name):
    """Infer business logic type from class content"""
    indicators = {
        "payment": ["payment", "transaction", "deposit", "withdrawal", "refund", "settlement"],
        "kyc": ["kyc", "verification", "identity", "document", "compliance"],
        "trading": ["trade", "order", "buy", "sell", "exchange", "market"],
        "wallet": ["wallet", "balance", "address", "key"],
        "auth": ["login", "auth", "token", "session", "password", "otp"],
        "notification": ["notification", "email", "sms", "push", "alert"],
        "admin": ["admin", "manage", "config", "settings", "control"]
    }

    content_lower = content.lower() + " " + class_name.lower()

    detected = []
    for logic_type, keywords in indicators.items():
        if any(kw in content_lower for kw in keywords):
            detected.append(logic_type)

    return detected


def calculate_complexity(content):
    """Calculate simple code complexity metrics"""
    lines = content.split("\n")
    non_empty_lines = [l for l in lines if l.strip() and not l.strip().startswith("//")]

    # Cyclomatic complexity indicators
    complexity_indicators = [
        "if ", "else", "for ", "while ", "case ", "catch ",
        "&&", "||", "?", "switch ", "try ", "return "
    ]

    complexity = 1  # Base complexity
    for line in non_empty_lines:
        for indicator in complexity_indicators:
            complexity += line.count(indicator)

    return {
        "total_lines": len(lines),
        "code_lines": len(non_empty_lines),
        "complexity_score": min(complexity, 100)  # Cap at 100
    }

def infer_purpose(svc_name):
    """Purpose is not guessed from the service name; left empty on purpose."""
    return ""

def build_manifest(root):
    print("=== Project Memory Indexer ===\n")

    # Step 1: Find services and libs
    print("[1/5] Discovering services...")
    services = find_services(root)
    print(f"  Found {len(services)} services")

    print("[2/5] Discovering libraries...")
    libs = find_libs(root)
    print(f"  Found {len(libs)} libraries")

    # Step 2: Scan each service
    print("[3/5] Scanning Java files in services...")
    for svc_name in services:
        print(f"  Scanning {svc_name}...")
        services[svc_name]["purpose"] = infer_purpose(svc_name)
        scan_java_files(root, svc_name, services[svc_name])

    # Step 3: Detect dependencies
    print("[4/5] Detecting inter-service dependencies...")
    detect_dependencies(root, services)

    # Step 4: Process enhanced metadata
    print("[4.5/5] Processing enhanced metadata...")
    for svc_name in services:
        # Deduplicate annotations
        if "all_annotations" in services[svc_name]:
            services[svc_name]["all_annotations"] = list(set(services[svc_name]["all_annotations"]))
        # Deduplicate design patterns
        if "design_patterns" in services[svc_name]:
            services[svc_name]["design_patterns"] = list(set(services[svc_name]["design_patterns"]))

    # Step 5: Build manifest
    print("[5/5] Building manifest...")

    manifest = {
        "_meta": {
            "generated_by": "project-memory-indexer",
            "project_root": root,
            "version": "2.2",
            "generated_at": datetime.now().isoformat(),
            "features": [
                "semantic_search",
                "conversation_memory",
                "enhanced_metadata",
                "design_patterns",
                "business_logic_detection",
                "feign_registry",
                "schema_registry",
                "kafka_registry",
                "test_coverage",
                "config_tracker",
                "impact_analysis"
            ]
        },
        "project": {
            "name": os.path.basename(os.path.abspath(root)) or "project",
            "tech_stack": ["Java", "Gradle (Kotlin DSL)"],
            "total_services": len(services),
            "total_libs": len(libs),
            "total_java_files": sum(s["java_files"] for s in services.values()),
            "total_lines_of_code": sum(s["lines_of_code"] for s in services.values())
        },
        "services": {},
        "libs": {},
        "key_flows": []
    }

    # Format services for manifest
    for svc_name, svc_info in services.items():
        manifest["services"][svc_name] = {
            "purpose": svc_info["purpose"],
            "path": svc_info["path"],
            "size": {
                "java_files": svc_info["java_files"],
                "lines_of_code": svc_info["lines_of_code"]
            },
            "packages": dict(sorted(svc_info["packages"].items(), key=lambda x: -x[1])),
            "controllers": sorted(svc_info["controllers"]),
            "api_endpoints": sorted(set(svc_info["api_endpoints"])),
            "entities": svc_info["entities"],
            "repositories": sorted(svc_info["repositories"]),
            "service_classes": sorted(svc_info["services_classes"], key=lambda x: x["name"] if isinstance(x, dict) else x),
            "kafka_topics": svc_info["kafka_topics"],
            "depends_on": svc_info["dependencies"],
            "enhanced_metadata": {
                "annotations": svc_info.get("all_annotations", []),
                "design_patterns": svc_info.get("design_patterns", [])
            }
        }

    # Format libs for manifest
    for lib_name, lib_info in libs.items():
        manifest["libs"][lib_name] = {
            "path": lib_info["path"],
            "java_files": lib_info["java_files"],
            "lines_of_code": lib_info["lines_of_code"],
            "key_classes": sorted(lib_info["key_classes"])
        }

    return manifest

if __name__ == "__main__":
    manifest = build_manifest(PROJECT_ROOT)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    output_path = os.path.join(OUTPUT_DIR, "project-manifest.json")

    with open(output_path, "w") as f:
        json.dump(manifest, f, indent=2)

    print(f"\n✅ Manifest written to {output_path}")
    print(f"   Services: {manifest['project']['total_services']}")
    print(f"   Libraries: {len(manifest['libs'])}")
    print(f"   Java files: {manifest['project']['total_java_files']}")
    print(f"   Lines of code: {manifest['project']['total_lines_of_code']}")

    # Build semantic index
    print("\n[6/7] Building semantic search index...")
    try:
        from semantic_search import build_semantic_index
        embeddings_count, metadata_count = build_semantic_index(manifest, PROJECT_ROOT)
        print(f"   Semantic index: {embeddings_count} embeddings, {metadata_count} documents")
    except Exception as e:
        print(f"   Warning: Semantic index build failed: {e}")

    # Initialize conversation memory with defaults
    print("\n[7/8] Initializing conversation memory...")
    try:
        from conversation_memory import initialize_default_patterns, initialize_common_solutions
        memory = initialize_default_patterns()
        memory = initialize_common_solutions()
        stats = memory.get_stats()
        print(f"   Patterns: {stats['total_patterns']}")
        print(f"   Solutions: {stats['total_solutions']}")
    except Exception as e:
        print(f"   Warning: Conversation memory init failed: {e}")

    # Build Feign client registry
    print("\n[8/8] Building Feign client registry...")
    try:
        from feign_registry import build_feign_registry
        feign_reg = build_feign_registry(manifest)
        feign_count = sum(
            len(s.get("feign_clients", []))
            for s in feign_reg.get("services", {}).values()
        )
        print(f"   Feign clients: {feign_count} across {len(feign_reg.get('services', {}))} services")
        # Save to disk
        feign_path = os.path.join(OUTPUT_DIR, "feign_registry.json")
        with open(feign_path, "w") as f:
            json.dump(feign_reg, f, indent=2)
        print(f"   Saved: {feign_path}")
    except Exception as e:
        print(f"   Warning: Feign registry build failed: {e}")

    # Build database schema registry
    print("\n[9/13] Building database schema registry...")
    try:
        from schema_registry import build_schema_registry
        schema_reg = build_schema_registry(manifest)
        print(f"   Entities: {len(schema_reg['entities'])}")
        print(f"   Tables: {len(schema_reg['tables'])}")
        print(f"   Relationships: {sum(len(v) for v in schema_reg['relationships'].values())}")
        # Save to disk
        schema_path = os.path.join(OUTPUT_DIR, "schema_registry.json")
        with open(schema_path, "w") as f:
            json.dump(schema_reg, f, indent=2)
        print(f"   Saved: {schema_path}")
    except Exception as e:
        print(f"   Warning: Schema registry build failed: {e}")

    # Build Kafka topic registry
    print("\n[10/13] Building Kafka topic registry...")
    try:
        from kafka_registry import build_kafka_registry
        kafka_reg = build_kafka_registry(manifest)
        print(f"   Topics: {len(kafka_reg['topics'])}")
        # Save to disk
        kafka_path = os.path.join(OUTPUT_DIR, "kafka_registry.json")
        with open(kafka_path, "w") as f:
            json.dump(kafka_reg, f, indent=2)
        print(f"   Saved: {kafka_path}")
    except Exception as e:
        print(f"   Warning: Kafka registry build failed: {e}")

    # Build test coverage report
    print("\n[11/13] Building test coverage report...")
    try:
        from test_coverage import build_test_coverage
        coverage = build_test_coverage(manifest)
        total_tests = sum(
            s.get("test_methods", 0)
            for s in coverage.get("services", {}).values()
        )
        print(f"   Test methods: {total_tests}")
        # Save to disk
        coverage_path = os.path.join(OUTPUT_DIR, "test_coverage.json")
        with open(coverage_path, "w") as f:
            json.dump(coverage, f, indent=2)
        print(f"   Saved: {coverage_path}")
    except Exception as e:
        print(f"   Warning: Test coverage build failed: {e}")

    # Build configuration registry
    print("\n[12/13] Building configuration registry...")
    try:
        from config_tracker import build_config_registry
        config_reg = build_config_registry(manifest)
        print(f"   Services with config: {len(config_reg['services'])}")
        # Save to disk
        config_path = os.path.join(OUTPUT_DIR, "config_registry.json")
        with open(config_path, "w") as f:
            json.dump(config_reg, f, indent=2)
        print(f"   Saved: {config_path}")
    except Exception as e:
        print(f"   Warning: Config registry build failed: {e}")

    print("\n=== Index Complete (v2.2) ===")
