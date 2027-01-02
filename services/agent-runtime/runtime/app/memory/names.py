"""Canonical tool names of the runtime-owned memory capability."""

MEMORY_SEARCH = "memory_search"
MEMORY_READ = "memory_read"
MEMORY_QUERY = "memory_query"
MEMORY_WRITE = "memory_write"
MEMORY_FORGET = "memory_forget"
MEMORY_INDEX_IGNORE = "memory_index_ignore"

# The five session-scoped memory card tools.
MEMORY_TOOL_NAMES: tuple[str, ...] = (
    MEMORY_SEARCH,
    MEMORY_READ,
    MEMORY_QUERY,
    MEMORY_WRITE,
    MEMORY_FORGET,
)

# Every memory-related runtime tool, including the suggestion ignore decision.
ALL_MEMORY_TOOL_NAMES: tuple[str, ...] = (*MEMORY_TOOL_NAMES, MEMORY_INDEX_IGNORE)
