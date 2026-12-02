"""
Database Schema Tracker
Tracks entity → table mappings, relationships, and schema info

Fixed in v1.1:
- Extracts ALL instance fields, not just @Column-annotated ones
- Detects relationships from field types (List<OrderEntity>, OrderEntity)
- Better @Id, @Enumerated, @Lob detection
- Improved index extraction from @Table annotation

v2.0 (AST):
- Extraction is now tree-sitter/AST based (java_ast.py) instead of a
  regex over raw fields plus a backward line-scan for "annotations above
  this field" (_extract_annotations_above), which was a text heuristic
  that could misattribute annotations across blank lines/comments.
"""

import os
from pathlib import Path
from typing import Dict, List

import java_ast

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")
SCHEMA_REGISTRY_FILE = os.path.join(DATA_DIR, "schema_registry.json")

_RELATIONSHIP_ANNOTATIONS = ("OneToMany", "ManyToOne", "OneToOne", "ManyToMany")

_PRIMITIVE_FIELD_TYPES = (
    'String', 'Integer', 'Long', 'Boolean', 'int', 'long',
    'boolean', 'Double', 'Float', 'BigDecimal', 'LocalDateTime',
    'LocalDate', 'Instant', 'UUID', 'byte[]', 'Date',
)


def _camel_to_snake(name: str) -> str:
    """Convert CamelCase to snake_case for column name inference"""
    import re as _re
    s1 = _re.sub(r'(.)([A-Z][a-z]+)', r'\1_\2', name)
    return _re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s1).lower()


def _as_bool(value) -> bool:
    return value == "true"


def extract_entity_schema(pf: "java_ast.ParsedJavaFile", class_name: str, file_path: str) -> Dict:
    """Extract database schema information from a parsed entity class"""
    if not (pf.has_class_annotation("Entity") or pf.has_class_annotation("Table")):
        return None

    schema = {
        "class_name": class_name,
        "table": None,
        "columns": [],
        "relationships": [],
        "indexes": [],
        "file_path": file_path.replace(PROJECT_ROOT, "")
    }

    # ---- Extract table name ----
    table_ann = pf.class_annotation("Table")
    if table_ann and table_ann.args.get("name"):
        schema["table"] = table_ann.args["name"]
    else:
        schema["table"] = _camel_to_snake(class_name.replace("Entity", ""))

    # ---- Extract ALL private instance fields (excludes static, e.g. serialVersionUID) ----
    for f in pf.fields:
        if "private" not in f.modifiers or f.is_static():
            continue
        if f.name == "serialVersionUID":
            continue
        if f.has_annotation("Transient"):
            continue

        rel_type = None
        rel_ann = None
        for rn in _RELATIONSHIP_ANNOTATIONS:
            a = f.annotation(rn)
            if a is not None:
                rel_type, rel_ann = rn, a
                break

        if rel_ann is not None:
            # ---- Handle as relationship ----
            rel_info = {"type": rel_type}

            target_entity = rel_ann.args.get("targetEntity")
            if target_entity:
                rel_info["target_entity"] = target_entity.split('.')[-1].replace(".class", "")
            elif "<" in f.type and ">" in f.type:
                # Infer from field type: List<OrderEntity> -> OrderEntity
                inner = f.type.split("<", 1)[1].rsplit(">", 1)[0].split(",")[0].strip()
                if inner and (inner[0].isalpha() or inner[0] == "_"):
                    rel_info["target_entity"] = inner
            elif f.type not in _PRIMITIVE_FIELD_TYPES:
                # The type itself is probably the related entity
                rel_info["target_entity"] = f.type

            mapped_by = rel_ann.args.get("mappedBy")
            if mapped_by:
                rel_info["mapped_by"] = mapped_by

            join_col_ann = f.annotation("JoinColumn")
            if join_col_ann and join_col_ann.args.get("name"):
                rel_info["join_column"] = join_col_ann.args["name"]

            rel_info["field_name"] = f.name
            schema["relationships"].append(rel_info)
        else:
            # ---- Handle as column ----
            col_info = {
                "name": f.name,
                "type": f.type,
            }

            if f.has_annotation("Id"):
                col_info["primary_key"] = True

            if f.has_annotation("GeneratedValue"):
                col_info["generated"] = True

            enum_ann = f.annotation("Enumerated")
            if enum_ann is not None:
                col_info["enumerated"] = True
                enum_val = enum_ann.args.get("_positional") or enum_ann.args.get("value")
                if isinstance(enum_val, str) and "EnumType." in enum_val:
                    col_info["enum_type"] = enum_val.split("EnumType.")[-1].strip()

            if f.has_annotation("Lob"):
                col_info["lob"] = True

            column_ann = f.annotation("Column")
            if column_ann is not None:
                if column_ann.args.get("name"):
                    col_info["column_name"] = column_ann.args["name"]
                if "nullable" in column_ann.args:
                    col_info["nullable"] = _as_bool(column_ann.args["nullable"])
                if _as_bool(column_ann.args.get("unique")):
                    col_info["unique"] = True
                if "length" in column_ann.args:
                    try:
                        col_info["length"] = int(column_ann.args["length"])
                    except (TypeError, ValueError):
                        pass
                if "updatable" in column_ann.args:
                    col_info["updatable"] = _as_bool(column_ann.args["updatable"])
                if "insertable" in column_ann.args:
                    col_info["insertable"] = _as_bool(column_ann.args["insertable"])

            schema["columns"].append(col_info)

    # ---- Extract indexes / unique constraints from @Table annotation ----
    # e.g. @Table(... indexes = { @Index(name="idx_x", columnList="col1,col2"), ... })
    # A single-element array can be written without braces in Java
    # (uniqueConstraints = @UniqueConstraint(...)), which parses as one bare
    # annotation dict rather than a list - normalize both to a list.
    if table_ann is not None:
        table_indexes = table_ann.args.get("indexes") or []
        if isinstance(table_indexes, dict):
            table_indexes = [table_indexes]
        for idx in table_indexes:
            if not isinstance(idx, dict):
                continue
            idx_args = idx.get("args", {})
            idx_name = idx_args.get("name") or ""
            idx_columns = idx_args.get("columnList") or ""
            if idx_name or idx_columns:
                schema["indexes"].append({
                    "name": idx_name,
                    "columns": idx_columns
                })

        table_unique_constraints = table_ann.args.get("uniqueConstraints") or []
        if isinstance(table_unique_constraints, dict):
            table_unique_constraints = [table_unique_constraints]
        for uc in table_unique_constraints:
            if not isinstance(uc, dict):
                continue
            uc_args = uc.get("args", {})
            uc_name = uc_args.get("name") or ""
            uc_cols_raw = uc_args.get("columnNames")
            uc_cols = ", ".join(uc_cols_raw) if isinstance(uc_cols_raw, list) else (uc_cols_raw or "")
            if uc_name or uc_cols:
                schema["indexes"].append({
                    "name": uc_name,
                    "columns": uc_cols,
                    "unique": True
                })

    return schema


def build_schema_registry(manifest: dict) -> Dict:
    """Build complete database schema registry"""
    registry = {
        "_meta": {
            "generated_by": "schema-registry",
            "project_root": PROJECT_ROOT,
            "version": "1.1"
        },
        "entities": {},
        "tables": {},
        "relationships": {}
    }

    services = manifest.get("services", {})

    for svc_name, svc_info in services.items():
        service_path = os.path.join(PROJECT_ROOT, svc_info["path"])

        if not os.path.exists(service_path):
            continue

        entities = svc_info.get("entities", [])

        for entity_info in entities:
            class_name = entity_info.get("class", "")
            table_name = entity_info.get("table", "")

            if not class_name:
                continue

            # Find and read the entity file
            java_files = list(Path(service_path).rglob(f"**/{class_name}.java"))
            java_files = [f for f in java_files if "/build/" not in str(f)]

            if not java_files:
                continue

            # Only process the first match (avoid duplicates)
            java_file = java_files[0]
            try:
                pf = java_ast.parse_file(java_file)
                if pf is None:
                    continue
                schema = extract_entity_schema(
                    pf, class_name, str(java_file)
                )

                if schema and schema["table"]:
                    registry["entities"][class_name] = {
                        "service": svc_name,
                        "table": schema["table"],
                        "columns": schema["columns"],
                        "relationships": schema["relationships"],
                        "indexes": schema["indexes"],
                        "file_path": schema["file_path"]
                    }

                    # Build reverse lookup: table -> entity
                    registry["tables"][schema["table"]] = {
                        "entity": class_name,
                        "service": svc_name
                    }

                    # Track relationships
                    for rel in schema["relationships"]:
                        target = rel.get("target_entity")
                        if target:
                            if target not in registry["relationships"]:
                                registry["relationships"][target] = []
                            registry["relationships"][target].append({
                                "from_entity": class_name,
                                "service": svc_name,
                                "type": rel["type"],
                                "field": rel.get("field_name", "")
                            })

            except Exception as e:
                print(f"  Warning: Error processing {class_name}: {e}")

    return registry


def get_entity_summary(entity_name: str) -> Dict:
    """Get summary for a specific entity"""
    import json

    if not os.path.exists(SCHEMA_REGISTRY_FILE):
        return {"error": "Schema registry not found"}

    with open(SCHEMA_REGISTRY_FILE, 'r') as f:
        registry = json.load(f)

    if entity_name in registry.get("entities", {}):
        return registry["entities"][entity_name]

    # Try to find by partial match
    for ent_name, ent_data in registry.get("entities", {}).items():
        if entity_name.lower() in ent_name.lower():
            return ent_data

    return {"error": f"Entity {entity_name} not found"}


if __name__ == "__main__":
    import json

    # Load manifest
    manifest_path = os.path.join(DATA_DIR, "project-manifest.json")
    with open(manifest_path, 'r') as f:
        manifest = json.load(f)

    print("=== Building Database Schema Registry (v1.1) ===")
    registry = build_schema_registry(manifest)

    # Save registry
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(SCHEMA_REGISTRY_FILE, 'w') as f:
        json.dump(registry, f, indent=2)

    print(f"\n✅ Schema registry written to {SCHEMA_REGISTRY_FILE}")
    print(f"   Entities: {len(registry['entities'])}")
    print(f"   Tables: {len(registry['tables'])}")

    # Show column counts per entity to verify extraction
    total_columns = 0
    total_relationships = 0
    for ent_name, ent_data in registry["entities"].items():
        col_count = len(ent_data.get("columns", []))
        rel_count = len(ent_data.get("relationships", []))
        total_columns += col_count
        total_relationships += rel_count
        if col_count > 0:
            print(f"   {ent_name}: {col_count} columns, {rel_count} relationships")

    print(f"\n   Total columns extracted: {total_columns}")
    print(f"   Total relationships: {total_relationships}")
    if total_columns == 0:
        print("   ⚠️  WARNING: No columns extracted! Check entity field patterns.")