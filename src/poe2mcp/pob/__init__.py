"""Path of Building (PoE2) engine: vendored upstream sources run headless inside LuaJIT (lupa).

setup.py   downloads/updates the official PoB-PoE2 release into VENDOR_DIR/pob/<tag>
codec.py   build-code / share-link decoding (pure Python, no PoB needed)
runtime.py worker process hosting PoB in LuaJIT, JSON commands over a Pipe
engine.py  async host API (PobEngine) with build storage + undo in STATE_DB
__main__   `python -m poe2mcp.pob check|update [tag]`: PoB release check / update
"""
