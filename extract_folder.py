#!/usr/bin/env python3
"""
Dump selected repository files into a single text file, honoring .gitignore,
sensible default ignore patterns, and extracting **only text-readable files**
(no binary blobs).

What’s new:
- Much larger default ignore list (build artifacts, caches, lockfiles, etc.).
- Accept kwargs (safe to pass extra keyword arguments).
- Extensions accept "*" to mean "all".
- Excludes can be provided as a space-separated list (CLI) or any of: string with
  commas/whitespace, list/tuple; glob patterns supported (fnmatch).
- **Binary detection**: only text-like files are included (BOM/UTF-8 checks + heuristics).
  You can override with `--include-binary` if ever needed.

Examples:
  # Everything (respecting gitignore + defaults), write to data.txt
  python script.py .

  # Only py,md; space-separated excludes; auto output "data.py"
  python script.py . -e py,md -x migrations tests docs

  # All extensions ("*"), but still allow manual exclude patterns
  python script.py . -e "*" -x "node_modules dist build"

  # With keyword args from another Python module
  from script import structure_directory_content
  structure_directory_content(
      input_dir=".",
      extensions="py,go",
      exclude=["migrations", "node_modules"],
      output_file="repo_dump.txt",
  )
"""
import argparse
import codecs
import fnmatch
import os
import sys
from typing import Iterable, List, Optional, Sequence, Tuple, Union

import pathspec


def _default_garbage_patterns() -> List[str]:
    """
    A broad default set of ignore patterns using gitwildmatch semantics.
    These complement (not replace) patterns found in .gitignore.
    """
    return [
        # VCS
        "**/.git/**",
        "**/.hg/**",
        "**/.svn/**",

        # OS cruft
        "**/.DS_Store",
        "**/Thumbs.db",

        # Node / JS
        "**/node_modules/**",
        "**/package-lock.json",
        "**/yarn.lock",
        "**/pnpm-lock.yaml",
        "**/bun.lockb",
        "**/.yarn/**",
        "**/.pnpm-store/**",
        "**/.parcel-cache/**",
        "**/.next/**",
        "**/.nuxt/**",
        "**/jspm_packages/**",
        "**/bower_components/**",

        # Python
        "**/__pycache__/**",
        "**/*.pyc",
        "**/*.pyo",
        "**/.pytest_cache/**",
        "**/.mypy_cache/**",
        "**/.ruff_cache/**",
        "**/.tox/**",
        "**/.coverage*",
        "**/coverage.xml",
        "**/.cache/**",
        "**/*.egg-info/**",
        "**/.venv/**",
        "uv.lock",
        "**/venv/**",
        "**/env/**",
        "**/.ipynb_checkpoints/**",
        "poetry.lock",
        "Pipfile.lock",

        # Go
        "go.work.sum",
        "go.sum",
        "*_minimock.go",

        # Java / Kotlin / Gradle
        "**/.gradle/**",
        "**/build/**",
        "**/target/**",
        "**/out/**",

        # General IDE / project files
        "**/.idea/**",
        "**/.vscode/**",
        ".next/",
        ".idea/",
        ".gradle/",

        # Web frameworks / uploads
        "static/uploads/*",

        # Terraform / Serverless
        "**/.terraform/**",
        "**/terraform.tfstate*",
        "**/.serverless/**",

        # Compiled / binaries / artifacts
        "**/*.class",
        "**/*.o",
        "**/*.a",
        "**/*.so",
        "**/*.dll",
        "**/*.exe",
        "**/*.dylib",
        "**/*.dSYM/**",
        "**/*.log",

        # Misc build outputs
        "**/dist/**",
        "**/.angular/**",
        "**/.svelte-kit/**",

        # Migrations (from original)
        "migrations/*.py",
        "**/migrations/*.py",

        # Locks from original (explicit)
        "package-lock.json",
    ]


def read_gitignore(input_dir: str, extra_patterns: Optional[Sequence[str]] = None) -> pathspec.PathSpec:
    """
    Build a PathSpec from .gitignore (if present) + default garbage patterns.
    """
    default_patterns = _default_garbage_patterns()
    if extra_patterns:
        default_patterns.extend(extra_patterns)

    # Deduplicate while preserving order
    seen = set()
    merged_defaults = []
    for p in default_patterns:
        if p not in seen:
            seen.add(p)
            merged_defaults.append(p)

    gitignore_path = os.path.join(input_dir, ".gitignore")
    if os.path.isfile(gitignore_path):
        with open(gitignore_path, "r", encoding="utf-8", errors="ignore") as gitignore_file:
            patterns = merged_defaults + list(gitignore_file)
            return pathspec.PathSpec.from_lines("gitwildmatch", patterns)
    else:
        return pathspec.PathSpec.from_lines("gitwildmatch", merged_defaults)


def _parse_extensions(extensions: Optional[Union[str, Iterable[str]]]) -> Optional[List[str]]:
    """
    Normalize extensions.

    Returns:
      None -> accept all
      ["py", "md", ...] -> accept files ending in these extensions (case-insensitive)
    """
    if extensions is None:
        return None

    # If user passed list/tuple/set
    if isinstance(extensions, (list, tuple, set)):
        items = list(extensions)
    else:
        # Accept both comma- and whitespace-separated
        raw = extensions.strip()
        if raw == "" or raw == "*":
            return None
        # split on commas or whitespace
        parts = [p for chunk in raw.split(",") for p in chunk.split()]
        items = [p for p in parts if p]

    # If any item is "*" -> all
    if any(it == "*" for it in items):
        return None

    # Normalize: strip leading dots and lower
    norm = [it.lower().lstrip(".") for it in items if it.strip() != ""]
    return norm or None


def _parse_exclude(exclude: Optional[Union[str, Iterable[str]]]) -> List[str]:
    """
    Normalize exclude patterns. Supports:
    - string with commas and/or whitespace separators
    - list/tuple/set of strings
    Patterns can be substrings or globs (fnmatch).
    """
    if exclude is None:
        return []
    if isinstance(exclude, (list, tuple, set)):
        items = [str(x) for x in exclude]
    else:
        raw = exclude.strip()
        if not raw:
            return []
        # split on commas first, then on whitespace inside each token
        items = [p for chunk in raw.split(",") for p in chunk.split()]
    # remove empties, dedupe preserve order
    seen = set()
    out: List[str] = []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _matches_extension(filename: str, exts: Optional[Sequence[str]]) -> bool:
    if exts is None:
        return True
    lname = filename.lower()
    for ext in exts:
        if lname.endswith(f".{ext}"):
            return True
    return False


def _nontext_ratio(chunk: bytes) -> float:
    """
    Ratio of control characters (excluding common whitespace).
    Treats bytes 0x20..0xFF as text-like to avoid penalizing non-ASCII.
    """
    if not chunk:
        return 0.0
    allowed = {7, 8, 9, 10, 12, 13, 27} | set(range(0x20, 0x100))
    nontext = sum(1 for b in chunk if b not in allowed)
    return nontext / len(chunk)


def _probe_text_encoding(path: str, blocksize: int = 8192, default: str = "utf-8") -> Tuple[bool, Optional[str]]:
    """
    Heuristically determine if file is text-like and pick a reasonable encoding.

    Strategy:
      - Empty files -> text.
      - NUL byte -> binary.
      - BOMs for UTF-8/16/32 -> text with that encoding.
      - Try UTF-8 decode -> if ok, text (utf-8).
      - Fallback heuristic: control-char ratio < 0.30 -> text (encoding unknown).
    """
    try:
        with open(path, "rb") as f:
            chunk = f.read(blocksize)
    except (PermissionError, IsADirectoryError, FileNotFoundError, OSError):
        return False, None

    if not chunk:
        return True, default

    # Quick binary checks
    if b"\x00" in chunk:
        return False, None

    # BOMs
    if chunk.startswith(codecs.BOM_UTF8):
        return True, "utf-8-sig"
    if chunk.startswith(codecs.BOM_UTF16_LE) or chunk.startswith(codecs.BOM_UTF16_BE):
        return True, "utf-16"
    if chunk.startswith(codecs.BOM_UTF32_LE) or chunk.startswith(codecs.BOM_UTF32_BE):
        return True, "utf-32"

    # Try UTF-8
    try:
        chunk.decode("utf-8")
        return True, "utf-8"
    except UnicodeDecodeError:
        pass

    # Heuristic on control chars
    if _nontext_ratio(chunk) < 0.30:
        return True, None

    return False, None


def _is_excluded(rel_path: str, patterns: Sequence[str]) -> bool:
    """
    Returns True if rel_path should be excluded based on patterns.
    Supports glob-style patterns via fnmatch as well as simple substring checks.
    """
    if not patterns:
        return False
    for pat in patterns:
        # Glob match
        if fnmatch.fnmatch(rel_path, pat):
            return True
        # Substring match
        if pat in rel_path:
            return True
    return False


def _parse_paths(items: Optional[Union[str, Iterable[str]]]) -> List[str]:
    out = []
    for it in _parse_exclude(items):
        it = it.strip().lstrip("./")
        it = it.rstrip("/")
        if it:
            out.append(it)
    return out


def _match_anchored(rel_path: str, pat: str) -> bool:
    rel = rel_path.replace(os.sep, "/")
    if rel == pat or rel.startswith(pat + "/"):
        return True
    if any(ch in pat for ch in "*?["):
        return fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, pat + "/*")
    return False


def _is_excluded_path(rel_path: str, patterns: Sequence[str]) -> bool:
    return any(_match_anchored(rel_path, p) for p in patterns)


def _is_included(rel_path: str, patterns: Sequence[str]) -> bool:
    if not patterns:
        return True
    return any(_match_anchored(rel_path, p) for p in patterns)


def _dir_can_contain_included(rel_dir: str, patterns: Sequence[str]) -> bool:
    if not patterns:
        return True
    rel = rel_dir.replace(os.sep, "/")
    for p in patterns:
        if any(ch in p for ch in "*?["):
            return True
        if rel == p or rel.startswith(p + "/") or p.startswith(rel + "/"):
            return True
    return False


def structure_directory_content(
    input_dir: str,
    output_file: Optional[str] = None,
    extensions: Optional[Union[str, Iterable[str]]] = None,
    exclude: Optional[Union[str, Iterable[str]]] = None,
    *,
    encoding: str = "utf-8",
    include_binary: bool = False,
    exclude_paths: Optional[Union[str, Iterable[str]]] = None,
    include: Optional[Union[str, Iterable[str]]] = None,
    append: bool = False,
    list_only: bool = False,
    header_prefix: str = "",
    **kwargs,
) -> Tuple[int, int]:
    gitignore_spec = read_gitignore(input_dir)

    exts = _parse_extensions(extensions)
    excl = _parse_exclude(exclude)
    excl_paths = _parse_paths(exclude_paths)
    incl = _parse_paths(include)

    if not output_file:
        if exts and len(exts) == 1:
            output_file = f"data.{exts[0]}"
        else:
            output_file = "data.txt"

    count, total = 0, 0
    mode = "a" if append else "w"
    outfile = None if list_only else open(output_file, mode, encoding=encoding, errors="ignore")
    try:
        for root, dirs, files in os.walk(input_dir):
            rel_root = os.path.relpath(root, input_dir)
            if rel_root == ".":
                rel_root = ""
            kept = []
            for d in sorted(dirs):
                full = os.path.join(root, d)
                rel_d = os.path.join(rel_root, d) if rel_root else d
                if gitignore_spec.match_file(full):
                    continue
                if _is_excluded_path(rel_d, excl_paths):
                    continue
                if not _dir_can_contain_included(rel_d, incl):
                    continue
                kept.append(d)
            dirs[:] = kept
            files = [
                f for f in sorted(files)
                if not gitignore_spec.match_file(os.path.join(root, str(f)))
            ]

            for file in files:
                if not _matches_extension(file, exts):
                    continue

                file_path = os.path.join(root, file)
                relative_path = os.path.relpath(file_path, input_dir)

                if _is_excluded(relative_path, excl):
                    continue
                if _is_excluded_path(relative_path, excl_paths):
                    continue
                if not _is_included(relative_path, incl):
                    continue

                is_text, detected_enc = _probe_text_encoding(file_path)
                if not is_text and not include_binary:
                    continue

                enc_to_use = detected_enc or encoding
                try:
                    with open(file_path, "r", encoding=enc_to_use, errors="ignore") as infile:
                        data = infile.read()
                except (UnicodeDecodeError, PermissionError, IsADirectoryError, FileNotFoundError, OSError):
                    continue

                shown = f"{header_prefix}{relative_path}"
                count += 1
                total += len(data)
                if list_only:
                    print(shown)
                    continue
                outfile.write(f"# {shown}\n")
                outfile.write(data)
                outfile.write("\n\n")
    finally:
        if outfile is not None:
            outfile.close()
    return count, total


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Concatenate repository TEXT files into a single text file (respects .gitignore and sensible defaults)."
    )
    p.add_argument(
        "input_dirs",
        nargs="*",
        default=["."],
        help="Directories to scan (default: current directory). Several may be given.",
    )
    p.add_argument(
        "-o", "--output-file",
        dest="output_file",
        default=None,
        help="Output file path (default: data.txt or data.<ext> if single extension given).",
    )
    p.add_argument(
        "-e", "--extensions",
        dest="extensions",
        default=None,
        help='Comma/space-separated list of extensions (e.g., "py,md"). Use "*" for all.',
    )
    p.add_argument(
        "-x", "--exclude",
        dest="exclude",
        nargs="*",
        default=None,
        help="Space-separated exclude patterns (substring or glob anywhere in the path).",
    )
    p.add_argument(
        "-X", "--exclude-path",
        dest="exclude_paths",
        nargs="*",
        default=None,
        help="Anchored excludes: exact relative path, a directory (prefix), or an anchored glob.",
    )
    p.add_argument(
        "-i", "--include",
        dest="include",
        nargs="*",
        default=None,
        help="Only include files under these anchored paths/globs (applied after excludes).",
    )
    p.add_argument(
        "-a", "--append",
        dest="append",
        action="store_true",
        help="Append to the output file instead of overwriting it.",
    )
    p.add_argument(
        "--list",
        dest="list_only",
        action="store_true",
        help="Print the files that would be included and write nothing.",
    )
    p.add_argument(
        "--encoding",
        dest="encoding",
        default="utf-8",
        help="Default encoding used to read files (fallback when detection is inconclusive).",
    )
    p.add_argument(
        "--include-binary",
        dest="include_binary",
        action="store_true",
        help="Include files even if they appear binary (NOT recommended).",
    )
    return p


def _from_cli(argv: Sequence[str]) -> None:
    # Backwards-compatible interactive mode if no CLI args
    if len(argv) == 1:
        input_directory = input("directory path: ").strip() or "."
        output_filename = input("output file name (optional): ").strip()
        file_extensions = input('file extensions separated by commas or spaces (optional, "*" for all): ').strip()
        exclude_patterns_input = input("exclude patterns separated by spaces or commas (optional): ").strip()

        structure_directory_content(
            input_dir=input_directory,
            output_file=output_filename if output_filename else None,
            extensions=file_extensions if file_extensions else None,
            exclude=exclude_patterns_input if exclude_patterns_input else None,
        )
        return

    parser = _build_arg_parser()
    args = parser.parse_args(argv[1:])

    def _flatten(v):
        if v is None:
            return None
        return v[0] if len(v) == 1 else v

    roots = args.input_dirs or ["."]
    multi = len(roots) > 1
    count, total = 0, 0
    for i, root in enumerate(roots):
        prefix = (os.path.normpath(root).replace(os.sep, "/") + "/") if multi else ""
        c, t = structure_directory_content(
            input_dir=root,
            output_file=args.output_file,
            extensions=args.extensions,
            exclude=_flatten(args.exclude),
            encoding=args.encoding,
            include_binary=args.include_binary,
            exclude_paths=_flatten(args.exclude_paths),
            include=_flatten(args.include),
            append=args.append or i > 0,
            list_only=args.list_only,
            header_prefix=prefix,
        )
        count += c
        total += t
    print(f"{count} files, {total} chars", file=sys.stderr)


if __name__ == "__main__":
    _from_cli(sys.argv)

