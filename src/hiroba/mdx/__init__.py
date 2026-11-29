"""Direct MDict (.mdx) dictionary reader support for Hiroba."""

from hiroba.mdx.reader import MDXError, MDXMetadata, MDXReader, extract_mdx_reading, sanitize_mdx_html

__all__ = [
    "MDXError",
    "MDXMetadata",
    "MDXReader",
    "extract_mdx_reading",
    "sanitize_mdx_html",
]
