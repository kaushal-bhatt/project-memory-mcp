"""
Test Coverage Tracker
Tracks test coverage per class and service

Fixed in v1.1:
- JUnit 5: @Test void methodName() works (no access modifier required)
- Also detects @ParameterizedTest, @RepeatedTest, @TestFactory
- Deduplicates test files (glob patterns no longer overlap)
- Better detection of what class is being tested

v2.0 (AST): test method / import / mock-field extraction is now
tree-sitter/AST based (java_ast.py) instead of regex.
"""

import os
from pathlib import Path
from typing import Dict, Set

import java_ast

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")
COVERAGE_FILE = os.path.join(DATA_DIR, "test_coverage.json")

_TEST_ANNOTATIONS = ("Test", "ParameterizedTest", "RepeatedTest", "TestFactory")
_MOCK_ANNOTATIONS = ("MockBean", "Mock", "InjectMocks", "Autowired")
_TESTED_CLASS_SUFFIXES = ('Service', 'ServiceImpl', 'Controller', 'Repository',
                          'Handler', 'Processor', 'Validator', 'Mapper', 'Client')


def find_test_files(service_path: str) -> list:
    """Find all test files in a service, deduplicated"""
    seen_paths: Set[str] = set()
    test_files = []

    for pattern in ["**/*Test.java", "**/*Tests.java", "**/*IT.java"]:
        for java_file in Path(service_path).rglob(pattern):
            file_str = str(java_file)
            if "/build/" not in file_str and file_str not in seen_paths:
                # Only include files under src/test/
                if "/src/test/" in file_str:
                    seen_paths.add(file_str)
                    test_files.append(java_file)

    return test_files


def extract_test_info(test_file: Path) -> Dict:
    """Extract test class information"""
    try:
        pf = java_ast.parse_file(test_file)
        if pf is None:
            return None
        class_name = test_file.stem

        # Count test methods — JUnit 5 style (@Test, @ParameterizedTest,
        # @RepeatedTest, @TestFactory), regardless of access modifier/body shape.
        test_method_count = 0
        test_method_names = []

        for ann_name in _TEST_ANNOTATIONS:
            for m in pf.methods:
                if m.has_annotation(ann_name):
                    test_method_count += 1
                    test_method_names.append(m.name)

        # Find what classes are being tested (from imports and field declarations)
        imported_classes = []

        # Check imports for service/controller/repository classes
        for imp in pf.imports:
            cls = imp.split('.')[-1]
            # Include service, controller, repository, and other meaningful classes
            if cls.endswith(_TESTED_CLASS_SUFFIXES):
                imported_classes.append(cls)

        # Also check @MockBean and @Mock fields for what's being mocked
        for f in pf.fields:
            if any(f.has_annotation(a) for a in _MOCK_ANNOTATIONS):
                mock_type = f.type
                if mock_type and mock_type not in imported_classes and mock_type[0].isupper():
                    imported_classes.append(mock_type)

        # Infer tested class from test class name
        # FooServiceTest -> FooService, FooControllerIT -> FooController
        inferred = class_name
        for suffix in ('Test', 'Tests', 'IT', 'IntegrationTest'):
            if inferred.endswith(suffix):
                inferred = inferred[:-len(suffix)]
                break
        if inferred != class_name and inferred not in imported_classes:
            imported_classes.append(inferred)

        # Deduplicate
        imported_classes = list(dict.fromkeys(imported_classes))

        return {
            "class_name": class_name,
            "test_methods": test_method_count,
            "test_method_names": test_method_names[:20],  # Limit output
            "tests_for": imported_classes,
            "file_path": str(test_file).replace(PROJECT_ROOT, "")
        }
    except Exception as e:
        print(f"  Warning: Error reading {test_file}: {e}")
        return None


def build_test_coverage(manifest: dict) -> Dict:
    """Build test coverage report"""
    coverage = {
        "_meta": {
            "generated_by": "test-coverage-tracker",
            "project_root": PROJECT_ROOT,
            "version": "1.1"
        },
        "services": {}
    }

    services = manifest.get("services", {})

    for svc_name, svc_info in services.items():
        service_path = os.path.join(PROJECT_ROOT, svc_info["path"])

        if not os.path.exists(service_path):
            continue

        test_files = find_test_files(service_path)

        if not test_files:
            continue

        service_tests = []
        tested_classes = set()

        for test_file in test_files:
            test_info = extract_test_info(test_file)
            if test_info:
                service_tests.append(test_info)
                tested_classes.update(test_info["tests_for"])

        # Get production classes
        controllers = svc_info.get("controllers", [])
        service_classes = []
        if isinstance(svc_info.get("service_classes", []), list):
            for s in svc_info["service_classes"]:
                name = s["name"] if isinstance(s, dict) else s
                service_classes.append(name)

        # Calculate coverage
        all_production_classes = controllers + service_classes
        total_classes = len(all_production_classes)
        tested_class_count = sum(
            1 for cls in all_production_classes
            if any(cls in test.get("tests_for", []) for test in service_tests)
        )

        total_test_methods = sum(t["test_methods"] for t in service_tests)

        coverage["services"][svc_name] = {
            "test_files": len(test_files),
            "test_methods": total_test_methods,
            "production_classes": total_classes,
            "tested_classes": tested_class_count,
            "untested_classes": [
                cls for cls in all_production_classes
                if not any(cls in test.get("tests_for", []) for test in service_tests)
            ],
            "coverage_percent": round((tested_class_count / total_classes * 100) if total_classes > 0 else 0),
            "test_details": service_tests[:10]  # Limit output
        }

    return coverage


if __name__ == "__main__":
    import json

    # Load manifest
    manifest_path = os.path.join(DATA_DIR, "project-manifest.json")
    with open(manifest_path, 'r') as f:
        manifest = json.load(f)

    print("=== Building Test Coverage Report (v1.1) ===")
    coverage = build_test_coverage(manifest)

    # Save coverage
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(COVERAGE_FILE, 'w') as f:
        json.dump(coverage, f, indent=2)

    print(f"\n✅ Test coverage written to {COVERAGE_FILE}")

    total_test_methods = 0
    total_test_files = 0
    for svc, data in coverage.get("services", {}).items():
        total_test_methods += data['test_methods']
        total_test_files += data['test_files']
        print(f"\n  {svc}:")
        print(f"    Test files: {data['test_files']}")
        print(f"    Test methods: {data['test_methods']}")
        print(f"    Coverage: {data['coverage_percent']}% ({data['tested_classes']}/{data['production_classes']} classes)")
        if data['test_methods'] > 0:
            for t in data['test_details'][:3]:
                print(f"      {t['class_name']}: {t['test_methods']} tests → {t['tests_for']}")

    print(f"\n  TOTAL: {total_test_files} test files, {total_test_methods} test methods")
    if total_test_methods == 0:
        print("  ⚠️  WARNING: No test methods found! Check @Test annotation patterns.")