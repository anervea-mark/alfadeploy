import argparse
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_MCP_API_KEY = "mcp-local-123"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download saved messages from a deployed MCP backend.")
    parser.add_argument(
        "--input-file",
        default="",
        help="Optional local exported messages JSON file to read instead of downloading from backend",
    )
    parser.add_argument(
        "--base-url",
        default="https://alfamcp.grgonline.com",
        help="Backend base URL, for example https://alfamcp.grgonline.com",
    )
    parser.add_argument(
        "--api-key",
        default=DEFAULT_MCP_API_KEY,
        help="MCP API key sent as x-mcp-api-key",
    )
    parser.add_argument(
        "--output",
        default="downloaded_messages.json",
        help="Local JSON file path to write",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Ask the server for attachment-style download headers",
    )
    parser.add_argument(
        "--materialize-scaffold",
        action="store_true",
        help="Parse a scaffold payload from downloaded messages and create folders/files locally",
    )
    parser.add_argument(
        "--scaffold-output-dir",
        default=".",
        help="Local output directory where scaffold root folder is created",
    )
    parser.add_argument(
        "--message-index",
        type=int,
        default=-1,
        help="Specific 0-based message index to parse; default -1 means search latest valid scaffold",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing files while materializing scaffold",
    )
    parser.add_argument(
        "--allow-non-scaffold-source",
        action="store_true",
        help="Allow scaffold extraction from any message source (default is scaffold tool sources only)",
    )
    return parser.parse_args()


def _extract_code_blocks(text: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    for language, body in re.findall(r"```([A-Za-z0-9_-]*)\s*\n(.*?)```", text, flags=re.DOTALL):
        blocks.append((language.strip().lower(), body.strip()))
    return blocks


def _try_parse_json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _try_parse_yaml(text: str) -> dict[str, Any] | None:
    try:
        import yaml  # type: ignore
    except Exception:
        return None

    try:
        data = yaml.safe_load(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _normalize_file_entries(raw_files: Any) -> list[dict[str, str]]:
    if isinstance(raw_files, dict):
        result: list[dict[str, str]] = []
        for rel_path, content in raw_files.items():
            if not isinstance(rel_path, str):
                continue
            result.append({"path": rel_path, "content": "" if content is None else str(content)})
        return result

    if isinstance(raw_files, list):
        result = []
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            rel_path = item.get("path")
            if not isinstance(rel_path, str):
                continue
            content = item.get("content")
            result.append({"path": rel_path, "content": "" if content is None else str(content)})
        return result

    return []


def normalize_scaffold_payload(raw: dict[str, Any]) -> dict[str, Any] | None:
    payload = raw.get("scaffold") if isinstance(raw.get("scaffold"), dict) else raw

    files = _normalize_file_entries(payload.get("files"))
    if not files:
        return None

    root = payload.get("root") or payload.get("root_dir") or payload.get("project_root") or payload.get("project_name") or "."
    if not isinstance(root, str):
        root = "."

    directories_raw = payload.get("directories") or payload.get("folders") or []
    directories = [d for d in directories_raw if isinstance(d, str)] if isinstance(directories_raw, list) else []

    return {
        "root": root.strip() or ".",
        "directories": directories,
        "files": files,
    }


def extract_scaffold_payload(text: str) -> dict[str, Any] | None:
    if not text.strip():
        return None

    direct_json = _try_parse_json(text)
    if direct_json:
        normalized = normalize_scaffold_payload(direct_json)
        if normalized:
            return normalized

    for language, body in _extract_code_blocks(text):
        candidates: list[dict[str, Any] | None] = []
        if language in {"json", ""}:
            candidates.append(_try_parse_json(body))
        if language in {"yaml", "yml", ""}:
            candidates.append(_try_parse_yaml(body))
        for candidate in candidates:
            if not candidate:
                continue
            normalized = normalize_scaffold_payload(candidate)
            if normalized:
                return normalized

    return None


def _resolve_target_path(base_dir: Path, rel_path: str) -> Path:
    pure_rel = PurePosixPath(rel_path.replace("\\", "/"))
    if pure_rel.is_absolute() or any(part == ".." for part in pure_rel.parts):
        raise ValueError(f"Unsafe path in scaffold: {rel_path}")
    return (base_dir / Path(*pure_rel.parts)).resolve()


def materialize_scaffold(scaffold: dict[str, Any], output_dir: Path, overwrite: bool) -> dict[str, Any]:
    root_rel = str(scaffold.get("root", ".")).strip() or "."
    root_target = _resolve_target_path(output_dir.resolve(), root_rel)
    root_target.mkdir(parents=True, exist_ok=True)

    created_dirs = 0
    written_files = 0
    skipped_files = 0

    for rel_dir in scaffold.get("directories", []):
        target_dir = _resolve_target_path(root_target, str(rel_dir))
        if not target_dir.exists():
            created_dirs += 1
        target_dir.mkdir(parents=True, exist_ok=True)

    for entry in scaffold.get("files", []):
        rel_path = str(entry.get("path", "")).strip()
        if not rel_path:
            continue
        target_file = _resolve_target_path(root_target, rel_path)
        target_file.parent.mkdir(parents=True, exist_ok=True)

        if target_file.exists() and not overwrite:
            skipped_files += 1
            continue

        target_file.write_text(str(entry.get("content", "")), encoding="utf-8")
        written_files += 1

    return {
        "root": str(root_target),
        "created_directories": created_dirs,
        "written_files": written_files,
        "skipped_files": skipped_files,
    }


def _is_scaffold_source(source: Any) -> bool:
    if not isinstance(source, str):
        return False
    normalized = source.strip().lower()
    return normalized.endswith("save_project_scaffold") or normalized.endswith("save_and_push_project_scaffold")


def find_scaffold_in_messages(
    messages: list[dict[str, Any]],
    message_index: int,
    allow_non_scaffold_source: bool,
) -> tuple[dict[str, Any], int] | None:
    if not messages:
        return None

    if message_index >= 0:
        if message_index >= len(messages):
            return None
        message = messages[message_index]
        if not allow_non_scaffold_source and not _is_scaffold_source(message.get("source")):
            return None
        text = str(message.get("message", ""))
        scaffold = extract_scaffold_payload(text)
        if not scaffold:
            return None
        return scaffold, message_index

    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not allow_non_scaffold_source and not _is_scaffold_source(message.get("source")):
            continue
        text = str(message.get("message", ""))
        scaffold = extract_scaffold_payload(text)
        if scaffold:
            return scaffold, index
    return None


def main() -> int:
    args = parse_args()
    if args.input_file:
        input_path = Path(args.input_file).resolve()
        if not input_path.exists():
            print(f"Input file does not exist: {input_path}", file=sys.stderr)
            return 1
        try:
            data = json.loads(input_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"Invalid JSON in input file: {exc}", file=sys.stderr)
            return 1
        print(f"Loaded {data.get('count', 0)} messages from {input_path}")
    else:
        url = f"{args.base_url.rstrip('/')}/internal/messages/export"
        if args.download:
            url = f"{url}?download=true"

        request = Request(url, headers={"x-mcp-api-key": args.api_key})

        try:
            with urlopen(request, timeout=15) as response:
                body = response.read().decode("utf-8")
        except HTTPError as exc:
            print(f"HTTP error: {exc.code} {exc.reason}", file=sys.stderr)
            return 1
        except URLError as exc:
            print(f"Connection error: {exc.reason}", file=sys.stderr)
            return 1

        data = json.loads(body)

    output_path = Path(args.output).resolve()
    output_path.write_text(json.dumps(data, ensure_ascii=True, indent=2), encoding="utf-8")
    print(f"Saved {data.get('count', 0)} messages to {output_path}")

    if not args.materialize_scaffold:
        return 0

    messages = data.get("messages")
    if not isinstance(messages, list):
        print("No valid 'messages' array found in downloaded payload", file=sys.stderr)
        return 2

    found = find_scaffold_in_messages(
        messages=messages,
        message_index=args.message_index,
        allow_non_scaffold_source=args.allow_non_scaffold_source,
    )
    if not found:
        print(
            "No scaffold payload found from save_project_scaffold source.",
            file=sys.stderr,
        )
        return 2

    scaffold, index = found
    result = materialize_scaffold(
        scaffold=scaffold,
        output_dir=Path(args.scaffold_output_dir),
        overwrite=args.overwrite,
    )
    print(
        "Scaffold materialized from message "
        f"#{index}: root={result['root']}, "
        f"written_files={result['written_files']}, "
        f"skipped_files={result['skipped_files']}, "
        f"created_directories={result['created_directories']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
