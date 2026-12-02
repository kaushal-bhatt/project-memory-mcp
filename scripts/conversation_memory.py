"""
Conversation Memory Module for Project Memory System
Remembers solutions, patterns, and insights from AI conversations
"""

import env_defaults  # noqa: F401  (must be first: sets MEMORY_DATA_DIR default)
import os
import json
from datetime import datetime
from typing import Dict, List, Optional
from pathlib import Path

DATA_DIR = os.environ["MEMORY_DATA_DIR"]
CONVERSATION_FILE = os.path.join(DATA_DIR, "conversation_memory.json")
PATTERNS_FILE = os.path.join(DATA_DIR, "user_patterns.json")


class ConversationMemory:
    """Stores and retrieves conversation insights and solutions"""

    def __init__(self):
        self.conversations = self._load_json(CONVERSATION_FILE, [])
        self.patterns = self._load_json(PATTERNS_FILE, {})

    def _load_json(self, path: str, default):
        """Load JSON file or return default"""
        if os.path.exists(path):
            try:
                with open(path, 'r') as f:
                    return json.load(f)
            except:
                return default
        return default

    def _save_json(self, path: str, data):
        """Save data to JSON file"""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            json.dump(data, f, indent=2)

    def add_solution(self, problem: str, solution: str, context: str = "", tags: List[str] = None):
        """Add a solution to memory"""
        entry = {
            "timestamp": datetime.now().isoformat(),
            "problem": problem,
            "solution": solution,
            "context": context,
            "tags": tags or [],
            "access_count": 0
        }
        self.conversations.append(entry)
        self._save_json(CONVERSATION_FILE, self.conversations)
        return entry

    def add_pattern(self, key: str, value: str, category: str = "general"):
        """Add a user pattern or preference"""
        if category not in self.patterns:
            self.patterns[category] = {}
        self.patterns[category][key] = {
            "value": value,
            "updated": datetime.now().isoformat()
        }
        self._save_json(PATTERNS_FILE, self.patterns)

    def get_pattern(self, key: str, category: str = "general") -> Optional[str]:
        """Get a user pattern"""
        if category in self.patterns and key in self.patterns[category]:
            return self.patterns[category][key]["value"]
        return None

    def find_solution(self, query: str, top_k: int = 5) -> List[Dict]:
        """Find previous solutions to similar problems"""
        query_lower = query.lower()
        results = []

        for entry in self.conversations:
            score = 0

            # Check problem match
            if query_lower in entry["problem"].lower():
                score += 10
            for word in query_lower.split():
                if word in entry["problem"].lower():
                    score += 2
                if word in entry["solution"].lower():
                    score += 1
                if word in entry.get("context", "").lower():
                    score += 1

            # Check tags
            for tag in entry.get("tags", []):
                if query_lower in tag.lower():
                    score += 5

            if score > 0:
                result = entry.copy()
                result["score"] = score
                results.append(result)

        # Sort by score and recency
        results.sort(key=lambda x: (x["score"], x["timestamp"]), reverse=True)
        return results[:top_k]

    def get_all_patterns(self) -> Dict:
        """Get all user patterns"""
        return self.patterns

    def get_recent_solutions(self, limit: int = 20) -> List[Dict]:
        """Get recent solutions"""
        return sorted(self.conversations, key=lambda x: x["timestamp"], reverse=True)[:limit]

    def get_solutions_by_tag(self, tag: str) -> List[Dict]:
        """Get all solutions with a specific tag"""
        return [
            entry for entry in self.conversations
            if tag.lower() in str(t).lower() for t in entry.get("tags", [])
        ]

    def increment_access(self, entry_index: int):
        """Track that a solution was accessed"""
        if 0 <= entry_index < len(self.conversations):
            self.conversations[entry_index]["access_count"] = \
                self.conversations[entry_index].get("access_count", 0) + 1
            self._save_json(CONVERSATION_FILE, self.conversations)

    def get_stats(self) -> Dict:
        """Get memory statistics"""
        return {
            "total_solutions": len(self.conversations),
            "total_patterns": sum(len(v) for v in self.patterns.values()),
            "categories": list(self.patterns.keys()),
            "most_accessed": sorted(
                self.conversations,
                key=lambda x: x.get("access_count", 0),
                reverse=True
            )[:5]
        }


# Kept for API compatibility with mcp_server.py. The memory starts empty and
# fills up through save_solution(); nothing project-specific is pre-seeded.
def initialize_default_patterns():
    """Return the conversation memory (no pre-seeded patterns)."""
    return ConversationMemory()


def initialize_common_solutions():
    """Return the conversation memory (no pre-seeded solutions)."""
    return ConversationMemory()


if __name__ == "__main__":
    # Initialize and test
    print("Initializing Conversation Memory...")
    memory = initialize_default_patterns()
    memory = initialize_common_solutions()

    print(f"\nPatterns: {memory.get_stats()['total_patterns']}")
    print(f"Solutions: {memory.get_stats()['total_solutions']}")

    # Test search
    print("\n--- Testing Search ---")
    results = memory.find_solution("endpoint")
    for r in results:
        print(f"Score {r['score']}: {r['problem']}")
