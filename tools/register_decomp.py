"""Register reviewed audits and maintain the project declaration header."""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path


def normalized(declaration):
    return re.sub(r"\s+", " ", declaration).strip()


def signature_key(declaration):
    match = re.fullmatch(r"(.+?)\b[A-Za-z_]\w*\s*\((.*)\);", normalized(declaration))
    if not match:
        raise ValueError(f"Unsupported declaration: {declaration}")
    arguments = []
    for argument in match.group(2).split(","):
        argument = normalized(argument)
        if argument in ("", "void"):
            continue
        if not re.fullmatch(r"(?:const\s+)?(?:unsigned|signed)?\s*[A-Za-z_]\w*", argument):
            argument = re.sub(r"\s*\*?\s*[A-Za-z_]\w*(?:\s*\[[^]]*\])?$", "", argument)
        arguments.append(re.sub(r"\s*\*\s*", "*", normalized(argument)))
    return normalized(match.group(1)) + "(" + ",".join(arguments) + ")"


def declaration_header(root, header=None):
    root = Path(root).resolve()
    if header is None:
        config_path = root / "xport-project.json"
        config = json.loads(config_path.read_text(encoding="utf-8-sig")) if config_path.is_file() else {}
        header = config.get("paths", {}).get("declaration_header", "src/batch.h")
    if not isinstance(header, (str, Path)) or not str(header):
        raise ValueError("Declaration header must be a nonempty project path")
    path = (root / header).resolve()
    path.relative_to(root)
    return path


def update_headers(root, sources, replacements, header=None):
    header_path = declaration_header(root, header)
    header = header_path.read_text(encoding="utf-8")
    known = {}
    for line in header.splitlines():
        declaration = line.strip()
        if re.search(r"\(\s*\*\s*[A-Za-z_]\w*\s*\)", declaration):
            continue
        match = re.search(r"([A-Za-z_]\w*)\s*\([^;]*\);$", declaration)
        if match:
            known[match.group(1)] = (normalized(declaration), signature_key(declaration))
    pattern = re.compile(r"^(?!static\b)((?:[A-Za-z_]\w*\s+)+\*?\s*([A-Za-z_]\w*)\s*\([^;{}]*\))\s*\{", re.MULTILINE)
    conflicts = []

    for name in sources:
        source = (root / name).resolve()
        source.relative_to(root)
        text = source.read_text(encoding="utf-8")
        additions = []
        for match in pattern.finditer(text):
            declaration = match.group(1) + ";"
            symbol = match.group(2)
            if symbol in known:
                existing, key = known[symbol]
                if key != signature_key(declaration):
                    if symbol not in replacements:
                        conflicts.append(f"{symbol}: {existing} vs {normalized(declaration)}")
                        continue
                    replacement = normalized(declaration)
                    header = header.replace(existing, replacement, 1)
                    known[symbol] = (replacement, signature_key(declaration))
                    print(f"Header {name}: replaced {symbol}")
                continue
            known[symbol] = (normalized(declaration), signature_key(declaration))
            additions.append(declaration)
        if additions:
            addition = f"\n/* {name} */\n" + "\n".join(additions) + "\n"
            header = header.rsplit("#endif", 1)[0].rstrip() + "\n" + addition + "\n#endif\n"
        print(f"Header {name}: {len(additions)} new declarations")
    if conflicts:
        raise ValueError("Conflicting declarations:\n" + "\n".join(conflicts))
    header_path.write_text(header, encoding="utf-8")


def remove_declarations(root, symbols, header=None):
    header_path = declaration_header(root, header)
    header = header_path.read_text(encoding="utf-8")
    removed = set()
    lines = []
    for line in header.splitlines(keepends=True):
        match = re.search(r"([A-Za-z_]\w*)\s*\([^;]*\);\s*(?:\r?\n)?$", line)
        if match and match.group(1) in symbols:
            removed.add(match.group(1))
            continue
        lines.append(line)
    missing = symbols - removed
    if missing:
        raise ValueError("Declarations not found: " + ", ".join(sorted(missing)))
    header_path.write_text("".join(lines), encoding="utf-8")
    for symbol in sorted(removed):
        print(f"Header: removed {symbol}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True, help="Project root containing xport-project.json")
    parser.add_argument("--header", metavar="HEADER", help="Override paths.declaration_header (default src/batch.h)")
    parser.add_argument("--update-header", action="append", metavar="SOURCE", help="Add new external definitions to the declaration header; repeatable")
    parser.add_argument("--replace-declaration", action="append", default=[], metavar="SYMBOL", help="Replace a reviewed conflicting declaration; repeatable")
    parser.add_argument("--remove-declaration", action="append", default=[], metavar="SYMBOL", help="Remove a redundant SDK declaration; repeatable")
    parser.add_argument("audits", nargs="*", help="Project-relative audit JSON paths")
    parser.add_argument("--address", action="append", help="Register only this address; repeatable")
    args = parser.parse_args()
    if not args.audits and not args.update_header and not args.remove_declaration:
        parser.error("provide audits, --update-header or --remove-declaration")
    root = Path(args.project).resolve()
    if args.remove_declaration:
        remove_declarations(root, set(args.remove_declaration), args.header)
    if args.update_header:
        update_headers(root, args.update_header, set(args.replace_declaration), args.header)
    if not args.audits:
        return
    config = json.loads((root / "xport-project.json").read_text(encoding="utf-8"))
    xport = Path(config["toolset"]) / "xport.py"
    selected = {int(value, 0) for value in args.address} if args.address else None
    registered = 0

    for name in args.audits:
        evidence = (root / name).resolve()
        evidence.relative_to(root)
        document = json.loads(evidence.read_text(encoding="utf-8"))
        functions = document.get("functions", [document])
        for function in functions:
            address = int(function["address"], 0)
            if selected is not None and address not in selected:
                continue
            if not function.get("complete_mips_audit") or function.get("unresolved_semantics") != []:
                raise ValueError(f"Incomplete audit: {function['address']}")
            image = function.get("image") or document.get("image")
            source = function.get("source") or document.get("source")
            if not isinstance(image, str) or not image or not isinstance(source, str) or not source:
                raise ValueError(f"Audit needs image and source: {function['address']}")
            command = [
                sys.executable, "-B", str(xport), "--project", str(root),
                "project_context", "decompile", "--image", image,
                "--address", function["address"], "--source", source,
                "--symbol", function["symbol"], "--complete", "--evidence", name,
            ]
            result = subprocess.run(command, cwd=root, text=True, capture_output=True)
            if result.returncode:
                sys.stdout.write(result.stdout)
                sys.stderr.write(result.stderr)
                raise SystemExit(result.returncode)
            print(f"Registered {function['address']} {function['symbol']}")
            registered += 1
    print(f"Total: {registered}")


if __name__ == "__main__":
    main()
