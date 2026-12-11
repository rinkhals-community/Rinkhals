"""Constants shared by mmu_ace and the modules split out of it.

Here so a sibling can use them without importing mmu_ace.py itself; mmu_ace
re-exports every name.
"""

# A tool or gate that is not known (nothing selected, no tool uses a gate).
TOOL_GATE_UNKNOWN = -1
# The bypass: filament fed past the ACE, from the external spool.
TOOL_GATE_BYPASS = -2
