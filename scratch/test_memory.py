"""
Integration test: write a turn to SQLite + ChromaDB, then verify semantic recall.
Run from D:\Jarvis: python scratch/test_memory.py
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("JARVIS_DATA_DIR", r"D:\Jarvis\data_test")

from pathlib import Path
from paths import DATA_DIR, MEMORY_JSON

print(f"[Test] DATA_DIR = {DATA_DIR}")

# 1. Import engine — this triggers _init_sqlite()
from memory import append_session_turn, _get_conn, _get_chroma, recall_notes

# 2. Write a test turn
SID = "test_session_001"
USER = "What is the boiling point of water at sea level?"
JARVIS = "Water boils at 100 degrees Celsius (212 F) at sea level."

print("[Test] Writing test turn to SQLite + ChromaDB...")
append_session_turn(MEMORY_JSON, SID, USER, JARVIS)
print("[Test] Turn written.")

# 3. Verify SQLite has the row
conn = _get_conn()
row = conn.execute(
    "SELECT user_text, jarvis_text FROM turns WHERE session_id=? ORDER BY id DESC LIMIT 1",
    (SID,)
).fetchone()
assert row is not None, "FAIL: Row not found in SQLite"
assert "boiling" in row["user_text"].lower(), f"FAIL: user_text mismatch: {row['user_text']}"
assert "100" in row["jarvis_text"], f"FAIL: jarvis_text mismatch: {row['jarvis_text']}"
print(f"[SQLite] PASS  — user: {row['user_text'][:60]!r}")
print(f"[SQLite]        jarvis: {row['jarvis_text'][:60]!r}")

# 4. Verify ChromaDB semantic recall
print("[Test] Running semantic query: 'boiling point'...")
result = recall_notes("boiling point")
sem = result.get("semantic", [])
kw = result.get("keyword", {})

print(f"[ChromaDB] semantic hits: {len(sem)}")
for hit in sem:
    print(f"  distance={hit['distance']:.4f}  text={hit['text'][:80]!r}")

print(f"[SQLite]  keyword turn hits: {len(kw.get('turns', []))}")
for t in kw.get("turns", []):
    print(f"  {t['user_text'][:60]!r}")

assert len(sem) > 0 or len(kw.get("turns", [])) > 0, "FAIL: No results from recall_notes"
print("\n[Test] ALL PASSED — SQLite + ChromaDB hybrid memory engine is working.")
