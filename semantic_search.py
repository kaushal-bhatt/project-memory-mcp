"""
Semantic Search Module for Project Memory System
Provides vector-based semantic search for code using sentence transformers
"""

import os
import json
import pickle
from pathlib import Path
from typing import List, Dict, Tuple
import hashlib

# Optional: Use sentence-transformers for embeddings
# Falls back to keyword search if not available
try:
    from sentence_transformers import SentenceTransformer
    import numpy as np
    EMBEDDINGS_AVAILABLE = True
except ImportError:
    EMBEDDINGS_AVAILABLE = False
    print("Warning: sentence-transformers not available. Using keyword fallback.")

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/project")
DATA_DIR = os.environ.get("MEMORY_DATA_DIR", "/data")
INDEX_FILE = os.path.join(DATA_DIR, "semantic_index.pkl")


class SemanticIndex:
    """Vector-based semantic index for code search"""

    def __init__(self, model_name: str = "all-MiniLM-L6-v2"):
        self.model_name = model_name
        self.model = None
        self.embeddings = []
        self.metadata = []
        self.loaded = False

        if EMBEDDINGS_AVAILABLE:
            try:
                self.model = SentenceTransformer(model_name)
                self.loaded = True
            except Exception as e:
                print(f"Failed to load embedding model: {e}")
                self.loaded = False

    def embed_text(self, text: str) -> list:
        """Convert text to vector embedding"""
        if not self.loaded or not self.model:
            return None
        return self.model.encode(text, convert_to_numpy=True).tolist()

    def build_code_document(self, class_name: str, content: str, service: str, package: str) -> str:
        """Build a searchable document from code"""
        # Extract key elements
        lines = content.split("\n")

        doc_parts = [
            f"Class: {class_name}",
            f"Service: {service}",
            f"Package: {package}",
        ]

        # Find class-level comments
        in_class_comment = False
        class_comments = []
        for line in lines[:50]:  # Check first 50 lines
            stripped = line.strip()
            if "/**" in stripped or "/*" in stripped:
                in_class_comment = True
            if in_class_comment:
                class_comments.append(stripped.replace("*", "").strip())
                if "*/" in stripped:
                    in_class_comment = False
                    break

        if class_comments:
            doc_parts.append("Description: " + " ".join(class_comments))

        # Extract method names and their purposes
        import re
        methods = re.findall(r'(?:public|private|protected)\s+\w+\s+(\w+)\s*\([^)]*\)', content)
        if methods:
            doc_parts.append(f"Methods: {', '.join(methods[:15])}")  # Limit methods

        # Find annotations
        annotations = re.findall(r'@(\w+)', content)
        if annotations:
            unique_annotations = list(set(annotations))[:10]
            doc_parts.append(f"Annotations: {', '.join(unique_annotations)}")

        # Find REST endpoints
        mappings = re.findall(r'@(Get|Post|Put|Delete|Patch)Mapping\s*\(\s*["\']([^"\']*)', content)
        if mappings:
            endpoints = [f"{m} {p}" for m, p in mappings]
            doc_parts.append(f"Endpoints: {', '.join(endpoints)}")

        return "\n".join(doc_parts)

    def save_index(self, embeddings: list, metadata: list):
        """Save the semantic index to disk"""
        index_data = {
            "embeddings": embeddings,
            "metadata": metadata,
            "model_name": self.model_name
        }
        with open(INDEX_FILE, 'wb') as f:
            pickle.dump(index_data, f)

    def load_index(self) -> Tuple[list, list]:
        """Load the semantic index from disk"""
        if not os.path.exists(INDEX_FILE):
            return [], []

        with open(INDEX_FILE, 'rb') as f:
            index_data = pickle.load(f)

        return index_data.get("embeddings", []), index_data.get("metadata", [])

    def search(self, query: str, top_k: int = 10) -> List[Dict]:
        """Search for semantically similar code"""
        embeddings, metadata = self.load_index()

        if not embeddings or not metadata:
            return []

        if not self.loaded or not self.model:
            # Fallback: keyword matching
            return self._keyword_search(query, metadata, top_k)

        query_embedding = self.model.encode(query, convert_to_numpy=True)

        # Calculate cosine similarity
        similarities = []
        for emb in embeddings:
            emb_array = np.array(emb)
            similarity = np.dot(query_embedding, emb_array) / (
                np.linalg.norm(query_embedding) * np.linalg.norm(emb_array)
            )
            similarities.append(similarity)

        # Get top results
        top_indices = np.argsort(similarities)[::-1][:top_k]

        results = []
        for idx in top_indices:
            if similarities[idx] > 0.3:  # Similarity threshold
                result = metadata[idx].copy()
                result["similarity_score"] = float(similarities[idx])
                results.append(result)

        return results

    def _keyword_search(self, query: str, metadata: list, top_k: int) -> List[Dict]:
        """Fallback keyword search"""
        query_lower = query.lower()
        scores = []

        for item in metadata:
            score = 0
            query_terms = query_lower.split()

            # Check class name
            for term in query_terms:
                if term in item.get("class_name", "").lower():
                    score += 10
                if term in item.get("document", "").lower():
                    score += 1
                if term in item.get("service", "").lower():
                    score += 5

            scores.append(score)

        top_indices = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:top_k]

        results = []
        for idx in top_indices:
            if scores[idx] > 0:
                result = metadata[idx].copy()
                result["similarity_score"] = 0.5 + (scores[idx] / 100)  # Fake score
                results.append(result)

        return results


def build_semantic_index(manifest: dict, project_root: str) -> Tuple[int, int]:
    """Build semantic index from project manifest"""
    print("[semantic] Building semantic index...")

    index = SemanticIndex()

    all_embeddings = []
    all_metadata = []

    # Process services
    services = manifest.get("services", {})
    for service_name, service_info in services.items():
        service_path = os.path.join(project_root, service_info["path"])
        java_files = list(Path(service_path).rglob("*.java"))
        java_files = [f for f in java_files if "/build/" not in str(f)]

        for java_file in java_files:
            try:
                content = java_file.read_text(errors="ignore")
                class_name = java_file.stem

                # Skip test files
                if "test" in class_name.lower() or "/test/" in str(java_file):
                    continue

                # Find package
                import re
                pkg_match = re.search(r'package\s+([\w.]+);', content)
                package = pkg_match.group(1) if pkg_match else ""

                # Build document
                document = index.build_code_document(class_name, content, service_name, package)

                # Create embedding
                embedding = index.embed_text(document)
                if embedding is not None:
                    all_embeddings.append(embedding)
                else:
                    # Use hash as fake embedding for fallback
                    all_embeddings.append(hashlib.md5(document.encode()).hexdigest())

                # Store metadata
                metadata = {
                    "class_name": class_name,
                    "service": service_name,
                    "package": package,
                    "document": document,
                    "file_path": str(java_file).replace(project_root, ""),
                    "lines": len(content.split("\n"))
                }
                all_metadata.append(metadata)

            except Exception as e:
                print(f"  Error indexing {java_file}: {e}")

    # Process libraries
    libs = manifest.get("libs", {})
    for lib_name, lib_info in libs.items():
        lib_path = os.path.join(project_root, lib_info["path"])
        java_files = list(Path(lib_path).rglob("*.java"))
        java_files = [f for f in java_files if "/build/" not in str(f)]

        for java_file in java_files:
            try:
                content = java_file.read_text(errors="ignore")
                class_name = java_file.stem

                if "test" in class_name.lower():
                    continue

                pkg_match = re.search(r'package\s+([\w.]+);', content)
                package = pkg_match.group(1) if pkg_match else ""

                document = index.build_code_document(class_name, content, f"lib/{lib_name}", package)

                embedding = index.embed_text(document)
                if embedding is not None:
                    all_embeddings.append(embedding)
                else:
                    all_embeddings.append(hashlib.md5(document.encode()).hexdigest())

                metadata = {
                    "class_name": class_name,
                    "service": f"lib/{lib_name}",
                    "package": package,
                    "document": document,
                    "file_path": str(java_file).replace(project_root, ""),
                    "lines": len(content.split("\n"))
                }
                all_metadata.append(metadata)

            except Exception as e:
                print(f"  Error indexing {java_file}: {e}")

    # Save index
    if EMBEDDINGS_AVAILABLE:
        index.save_index(all_embeddings, all_metadata)
        print(f"[semantic] Index saved: {len(all_embeddings)} documents")
    else:
        print(f"[semantic] Metadata collected: {len(all_metadata)} documents (no embeddings)")

    return len(all_embeddings), len(all_metadata)


def search_code_by_meaning(query: str, top_k: int = 10) -> List[Dict]:
    """Search for code by semantic meaning"""
    index = SemanticIndex()
    results = index.search(query, top_k)
    return results


if __name__ == "__main__":
    # Test semantic search
    print("Testing Semantic Search...")
    results = search_code_by_meaning("user authentication login")
    print(f"\nFound {len(results)} results:")
    for r in results[:5]:
        print(f"  - {r['service']}: {r['class_name']} (score: {r.get('similarity_score', 0):.2f})")
