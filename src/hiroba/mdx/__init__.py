"""Direct MDict (.mdx / .mdd) dictionary and resource reader support for Hiroba."""

from hiroba.mdx.reader import (
    MDDReader,
    MDXError,
    MDXMetadata,
    MDXReader,
    extract_mdx_reading,
    find_sibling_mdd_files,
    sanitize_mdx_html,
)

__all__ = [
    "MDDReader",
    "MDXError",
    "MDXMetadata",
    "MDXReader",
    "extract_mdx_reading",
    "find_sibling_mdd_files",
    "sanitize_mdx_html",
]
