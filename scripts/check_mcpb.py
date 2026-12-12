"""Exercise the actual desktop bundle through its manifest command, without Google access."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import tempfile
import zipfile
from datetime import timedelta
from email.parser import BytesParser
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {
    "start_google_login",
    "google_login_status",
    "connection_status",
    "health_check",
    "list_projects",
    "list_datasets",
    "get_dataset",
    "list_tables",
    "get_table",
    "preview_table",
    "dry_run_query",
    "run_query",
    "get_query_results",
}


async def verify_server(
    parameters: StdioServerParameters, expected_server_version: str | None = None
) -> None:
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(
            read, write, read_timeout_seconds=timedelta(seconds=180)
        ) as client:
            await client.initialize()
            response = await client.list_tools()
            assert {tool.name for tool in response.tools} == EXPECTED_TOOLS
            for tool in response.tools:
                assert tool.annotations and tool.annotations.title
                assert tool.annotations.readOnlyHint is (
                    tool.name not in {"run_query", "start_google_login"}
                )
                assert tool.annotations.idempotentHint is (
                    tool.name not in {"run_query", "start_google_login"}
                )
                assert tool.annotations.destructiveHint is False
                assert tool.annotations.openWorldHint is (
                    tool.name
                    not in {"health_check", "connection_status", "google_login_status"}
                )
            status = await client.call_tool("connection_status", {})
            assert not status.isError
            assert status.structuredContent == {
                "server_version": expected_server_version
                or status.structuredContent["server_version"],
                "configuration_status": "configured",
                "auth_status": "unauthenticated",
                "live_access": "not_checked",
                "next_step": "Call start_google_login and open the link on this computer.",
            }
            health = await client.call_tool("health_check", {})
            assert not health.isError
            if expected_server_version is not None:
                assert (
                    health.structuredContent["server_version"]
                    == expected_server_version
                )
            print(
                "Running server:",
                health.structuredContent.get("server_version", "pre-0.1.1"),
            )
            assert health.structuredContent["status"] == "oauth_required"
            assert health.structuredContent["default_project"] == "smoke-project"
            assert health.structuredContent["maximum_bytes_billed"] == 1073741824
            invalid = await client.call_tool("list_projects", {"page_size": 0})
            assert invalid.isError
            invalid = await client.call_tool(
                "run_query", {"sql": "SELECT 1", "maximum_bytes_billed": 0}
            )
            assert invalid.isError


async def check_bundle(
    bundle: Path,
    expected_server_version: str | None = None,
    server_wheel: Path | None = None,
    installed_bundle: bool = False,
) -> None:
    if server_wheel is not None:
        if server_wheel.is_dir():
            wheels = list(server_wheel.glob("flin_bigquery_mcp-*.whl"))
            if len(wheels) != 1:
                raise ValueError("Expected exactly one candidate server wheel.")
            server_wheel = wheels[0]
        server_wheel = server_wheel.resolve(strict=True)
        with zipfile.ZipFile(server_wheel) as wheel:
            metadata_path = next(
                n for n in wheel.namelist() if n.endswith(".dist-info/METADATA")
            )
            metadata = BytesParser().parsebytes(wheel.read(metadata_path))
            assert metadata["Name"] == "flin-bigquery-mcp"
            expected_server_version = expected_server_version or metadata["Version"]
    if bundle.is_dir():
        candidates = list(bundle.glob("*.mcpb"))
        alias = bundle / "flin-bigquery-mcp.mcpb"
        if alias in candidates and len(candidates) == 2:
            versioned = next(p for p in candidates if p != alias)
            if alias.read_bytes() != versioned.read_bytes():
                raise ValueError("The stable alias must match the versioned installer.")
            candidates.remove(alias)
        if len(candidates) != 1:
            raise ValueError(
                "The bundle directory must contain exactly one .mcpb file."
            )
        bundle = candidates[0]
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("Install uv before running the bundle smoke test.")
    with tempfile.TemporaryDirectory(prefix="flin bigquery smoke ") as temporary:
        root = Path(temporary)
        with zipfile.ZipFile(bundle) as archive:
            for entry in archive.infolist():
                if not (root / entry.filename).resolve().is_relative_to(root.resolve()):
                    raise ValueError("Bundle contains an unsafe archive path.")
            archive.extractall(root)
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        config = manifest["server"]["mcp_config"]
        substitutions = {
            "__dirname": str(root),
            "user_config.google_client_id": "smoke-client-id",
            "user_config.google_client_secret": "smoke-client-secret",
            "user_config.default_project": "smoke-project",
            "user_config.location": "EU",
            "user_config.max_bytes_billed": "1073741824",
        }

        def substitute(value: str) -> str:
            for name, replacement in substitutions.items():
                value = value.replace("${" + name + "}", replacement)
            if "${" in value:
                raise ValueError("Unresolved manifest variable.")
            return value

        environment = {key: substitute(value) for key, value in config["env"].items()}
        environment.update(
            {
                "GOOGLE_BIGQUERY_TOKEN_PATH": str(root / "test-tokens" / "token.json"),
                "GOOGLE_BIGQUERY_TOKEN_DIR": str(root / "test-tokens"),
            }
        )
        for key in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"):
            if key in os.environ:
                environment[key] = os.environ[key]
        arguments = [substitute(value) for value in config["args"]]
        if server_wheel is not None:
            # Substitute only the dependency source in the temporary launcher.
            # uv --with uses a separate layer and cannot override PEP 723 resolution.
            # Post-publication checks omit this override and use the bundle unchanged.
            launcher = root / manifest["server"]["entry_point"]
            source = launcher.read_text(encoding="utf-8")
            dependency_line = next(
                line
                for line in source.splitlines()
                if line.startswith("# dependencies = ")
            )
            replacement = "# dependencies = " + json.dumps(
                [f"flin-bigquery-mcp @ {server_wheel.as_uri()}"]
            )
            launcher.write_text(
                source.replace(dependency_line, replacement, 1), encoding="utf-8"
            )
        parameters = StdioServerParameters(
            command=uv,
            args=arguments,
            env=environment,
            cwd=str(root),
        )
        manifest_tools = {tool["name"] for tool in manifest["tools"]}
        if installed_bundle:
            # An installed manifest predates newly added tools. MCP tool discovery
            # must expose the current server's tools without reinstalling the bundle.
            assert manifest_tools <= EXPECTED_TOOLS
        else:
            assert manifest_tools == EXPECTED_TOOLS
        await verify_server(parameters, expected_server_version)
        assert not (root / "test-tokens").exists(), (
            "Smoke test must never start OAuth or write tokens."
        )
        print(
            f"Bundle {manifest['version']}: {len(EXPECTED_TOOLS)} tools, configuration, annotations and validation verified."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--expected-server-version")
    parser.add_argument(
        "--installed-bundle",
        action="store_true",
        help="Verify a previously installed launcher against the current server tools.",
    )
    parser.add_argument(
        "--server-wheel",
        type=Path,
        help="Candidate wheel or directory for pre-publication testing.",
    )
    args = parser.parse_args()
    asyncio.run(
        check_bundle(
            args.bundle.resolve(),
            args.expected_server_version,
            args.server_wheel,
            args.installed_bundle,
        )
    )


if __name__ == "__main__":
    main()
