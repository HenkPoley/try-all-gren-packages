#!/usr/bin/env python3
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.request
from typing import Iterable, List


def run_cmd(cmd: List[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )


def parse_packages(output: str) -> List[str]:
    packages: List[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        tokens = line.split()
        match = next((t for t in tokens if "/" in t), None)
        if match:
            packages.append(match)
    return packages


def read_packages_from_file(path: str) -> List[str]:
    with open(path, "r", encoding="utf-8") as handle:
        return parse_packages(handle.read())


def read_packages_from_url(url: str) -> List[str]:
    with urllib.request.urlopen(url) as response:
        content_bytes = response.read()
    content = content_bytes.decode("utf-8", errors="replace")
    matches = re.findall(r"/package/([A-Za-z0-9_-]+/[A-Za-z0-9._-]+)", content)
    return list(dict.fromkeys(matches))


def sanitize_name(package: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", package)


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def cleanup_empty_package_dir(stderr: str) -> bool:
    match = re.search(r"(/[^\s]+/gren\.json)", stderr)
    if not match:
        return False
    gren_json_path = match.group(1).strip("'\"")
    package_dir = os.path.dirname(gren_json_path)
    try:
        if not os.path.isdir(package_dir):
            return False
        if os.listdir(package_dir):
            return False
    except OSError:
        return False
    # TODO: Gren compiler should redownload when an empty package dir exists.
    shutil.rmtree(package_dir)
    return True


def render_step(name: str, cmd: List[str], result: subprocess.CompletedProcess) -> str:
    cmd_str = " ".join(shlex.quote(part) for part in cmd)
    return "\n".join(
        [
            f"== {name} ==",
            f"command: {cmd_str}",
            f"exit_code: {result.returncode}",
            "--- stdout ---",
            result.stdout.rstrip(),
            "--- stderr ---",
            result.stderr.rstrip(),
            "",
        ]
    )


def ensure_clean_dir(path: str, overwrite: bool) -> bool:
    if os.path.isdir(path):
        if not overwrite:
            return False
        shutil.rmtree(path)
    os.makedirs(path, exist_ok=True)
    return True


def load_gren_json(project_dir: str) -> dict:
    path = os.path.join(project_dir, "gren.json")
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def save_gren_json(project_dir: str, data: dict) -> None:
    path = os.path.join(project_dir, "gren.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=4, sort_keys=True)
        handle.write("\n")


def package_in_gren_json(project_dir: str, package: str) -> bool:
    data = load_gren_json(project_dir)
    dependencies = data.get("dependencies")
    if isinstance(dependencies, dict):
        direct = dependencies.get("direct")
        indirect = dependencies.get("indirect")
        if isinstance(direct, dict) and package in direct:
            return True
        if isinstance(indirect, dict) and package in indirect:
            return True
    return False


def parse_missing_indirect(stderr: str) -> List[tuple[str, str]]:
    return re.findall(
        r"\n    ([A-Za-z0-9_-]+/[A-Za-z0-9._-]+) ([0-9]+\.[0-9]+\.[0-9]+)",
        stderr,
    )


def add_indirect_dependencies(project_dir: str, deps: List[tuple[str, str]]) -> bool:
    if not deps:
        return False
    data = load_gren_json(project_dir)
    dependencies = data.get("dependencies")
    if not isinstance(dependencies, dict):
        dependencies = {}
        data["dependencies"] = dependencies
    indirect = dependencies.get("indirect")
    if not isinstance(indirect, dict):
        indirect = {}
        dependencies["indirect"] = indirect
    changed = False
    for name, version in deps:
        if indirect.get(name) != version:
            indirect[name] = version
            changed = True
    if changed:
        save_gren_json(project_dir, data)
    return changed


def attempt_install(
    package_dir: str,
    package: str,
    install_cmd: List[str],
    log_parts: List[str],
    step_prefix: str,
) -> subprocess.CompletedProcess:
    result = run_cmd(install_cmd + [package], package_dir)
    log_parts.append(render_step(step_prefix, install_cmd + [package], result))
    current_result = result
    current_stderr = strip_ansi(current_result.stderr or "")
    if (
        current_result.returncode != 0
        and "MISSING INDIRECT DEPENDENCIES" in current_stderr
    ):
        for attempt in range(1, 6):
            missing = parse_missing_indirect(current_stderr)
            if not add_indirect_dependencies(package_dir, missing):
                break
            if missing:
                additions = ", ".join(f"{name} {version}" for name, version in missing)
                log_parts.append(
                    f"== indirect-fix ==\nadded to gren.json: {additions}\n"
                )
            retry_result = run_cmd(install_cmd + [package], package_dir)
            log_parts.append(
                render_step(
                    f"{step_prefix}-retry-{attempt}",
                    install_cmd + [package],
                    retry_result,
                )
            )
            current_result = retry_result
            if current_result.returncode == 0:
                break
            current_stderr = strip_ansi(current_result.stderr or "")
            if "MISSING INDIRECT DEPENDENCIES" not in current_stderr:
                break
    if current_result.returncode != 0 and (
        "ENOENT" in current_stderr or "No such file or directory" in current_stderr
    ):
        if cleanup_empty_package_dir(current_stderr):
            log_parts.append(
                "== cache-clean ==\nremoved empty cached package directory\n"
            )
            retry_result = run_cmd(install_cmd + [package], package_dir)
            log_parts.append(
                render_step(
                    f"{step_prefix}-retry-cache-clean",
                    install_cmd + [package],
                    retry_result,
                )
            )
            current_result = retry_result
    return current_result


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Create a fresh Gren project per package and install each package."
        )
    )
    parser.add_argument(
        "--packages-file",
        help="Optional path to a file containing package names.",
    )
    parser.add_argument(
        "--packages-url",
        default="https://packages.gren-lang.org/package",
        help="URL to fetch the package list from when --use-url is set.",
    )
    parser.add_argument(
        "--use-url",
        action="store_true",
        help="Fetch packages from --packages-url instead of using --list-cmd.",
    )
    parser.add_argument(
        "--list-cmd",
        default="gren package list",
        help="Command used to list packages when --packages-file is not provided.",
    )
    parser.add_argument(
        "--init-cmd",
        default="gren init",
        help="Command used to initialize a fresh Gren project.",
    )
    parser.add_argument(
        "--node-init-cmd",
        default="gren init --platform=node",
        help=(
            "Command used to initialize a node-targeted project when needed. "
            "Leave empty to disable."
        ),
    )
    parser.add_argument(
        "--install-cmd",
        default="gren package install",
        help="Command used to install a package in the project directory.",
    )
    parser.add_argument(
        "--projects-dir",
        default="projects",
        help="Directory to store per-package Gren projects.",
    )
    parser.add_argument(
        "--output-dir",
        default="output",
        help="Directory to store output lists and error logs.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing project directories.",
    )
    args = parser.parse_args()

    if args.packages_file:
        packages = read_packages_from_file(args.packages_file)
    elif args.use_url:
        packages = read_packages_from_url(args.packages_url)
    else:
        list_cmd = shlex.split(args.list_cmd)
        list_result = run_cmd(list_cmd, os.getcwd())
        if list_result.returncode != 0:
            sys.stderr.write(list_result.stderr)
            sys.stderr.write(
                "\nFailed to list packages. Provide --packages-file or --list-cmd.\n"
            )
            return 1
        packages = parse_packages(list_result.stdout)

    if not packages:
        sys.stderr.write("No packages found to process.\n")
        return 1

    projects_dir = os.path.abspath(args.projects_dir)
    output_dir = os.path.abspath(args.output_dir)
    errors_dir = os.path.join(output_dir, "errors")
    os.makedirs(projects_dir, exist_ok=True)
    if os.path.isdir(errors_dir):
        shutil.rmtree(errors_dir)
    os.makedirs(errors_dir, exist_ok=True)

    init_cmd = shlex.split(args.init_cmd)
    node_init_cmd = shlex.split(args.node_init_cmd) if args.node_init_cmd else []
    install_cmd = shlex.split(args.install_cmd)

    successful: List[str] = []

    for package in packages:
        package_dir = os.path.join(projects_dir, sanitize_name(package))
        if not ensure_clean_dir(package_dir, args.overwrite):
            error_path = os.path.join(errors_dir, f"{sanitize_name(package)}.log")
            with open(error_path, "w", encoding="utf-8") as handle:
                handle.write(f"Project directory exists: {package_dir}\n")
            continue

        log_parts: List[str] = []
        init_result = run_cmd(init_cmd, package_dir)
        log_parts.append(render_step("init", init_cmd, init_result))
        if init_result.returncode != 0:
            error_path = os.path.join(errors_dir, f"{sanitize_name(package)}.log")
            with open(error_path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(log_parts))
            continue

        current_result = attempt_install(
            package_dir, package, install_cmd, log_parts, "install"
        )
        current_stderr = strip_ansi(current_result.stderr or "")

        if current_result.returncode == 0:
            successful.append(package)
            continue

        if (
            current_stderr.strip() == ""
            and package_in_gren_json(package_dir, package)
        ):
            successful.append(package)
            continue

        if (
            current_result.returncode != 0
            and "targets the node platform" in current_stderr
            and node_init_cmd
        ):
            shutil.rmtree(package_dir)
            os.makedirs(package_dir, exist_ok=True)
            node_init_result = run_cmd(node_init_cmd, package_dir)
            log_parts.append(
                render_step("init-node", node_init_cmd, node_init_result)
            )
            if node_init_result.returncode == 0:
                node_result = attempt_install(
                    package_dir, package, install_cmd, log_parts, "install-node"
                )
                node_stderr = strip_ansi(node_result.stderr or "")
                if node_result.returncode == 0:
                    successful.append(package)
                    continue
                if (
                    node_stderr.strip() == ""
                    and package_in_gren_json(package_dir, package)
                ):
                    successful.append(package)
                    continue

        if current_result.returncode == 0:
            successful.append(package)
        else:
            error_path = os.path.join(errors_dir, f"{sanitize_name(package)}.log")
            with open(error_path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(log_parts))

    success_path = os.path.join(output_dir, "successful.txt")
    with open(success_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(successful))
        if successful:
            handle.write("\n")
    errors_list_path = os.path.join(output_dir, "errors.txt")
    with open(errors_list_path, "w", encoding="utf-8") as handle:
        error_logs = sorted(
            name for name in os.listdir(errors_dir) if name.endswith(".log")
        )
        for name in error_logs:
            package = name.replace(".log", "").replace("_", "/")
            handle.write(f"{package}\t{os.path.join('output', 'errors', name)}")
            handle.write("\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
