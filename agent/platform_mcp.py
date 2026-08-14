"""Optional MCP adapter for reading and writing external test-platform cases."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen


class PlatformGateway(Protocol):
    """Agent-facing boundary for an external test platform."""

    async def list_projects(self) -> dict[str, Any]: ...

    async def get_project_structure(self, *, project_id: str) -> dict[str, Any]: ...

    async def create_ui_case(
        self,
        *,
        scenario_id: str,
        name: str,
        description: str = "",
    ) -> dict[str, Any]: ...

    async def save_ui_case_source(
        self,
        *,
        case_id: str,
        source: str,
        change_summary: str,
    ) -> dict[str, Any]: ...

    async def get_ui_case(self, *, case_id: str) -> dict[str, Any]: ...

    async def save_case_source(
        self,
        *,
        case_id: str,
        source: str,
        change_summary: str,
    ) -> dict[str, Any]: ...

    async def get_case(self, *, case_id: str) -> dict[str, Any]: ...

    async def get_workbench_case(
        self,
        *,
        project_id: str,
        case_id: str,
    ) -> dict[str, Any]: ...

    async def resolve_runtime_context(
        self,
        *,
        project_id: str,
        environment_id: str = "",
        account_id: str = "",
        target_url: str = "",
    ) -> "PlatformRuntimeContext": ...

    async def verify_runtime_readiness(
        self,
        *,
        project_id: str,
        environment_id: str,
        case_id: str,
        case_version_id: str,
        account_id: str = "",
    ) -> dict[str, Any]: ...

    async def start_case_run(
        self,
        *,
        case_id: str,
        environment_id: str,
        case_version_id: str,
        account_id: str = "",
    ) -> dict[str, Any]: ...

    async def get_case_run(self, *, run_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class PlatformRuntimeContext:
    project_id: str
    environment_id: str
    account_id: str
    base_url: str
    requested_environment_id: str = ""
    environment_overridden_by_target_url: bool = False
    runtime_env: dict[str, str] = field(default_factory=dict, repr=False)


def _literal_captcha_from_login_config(config: Any) -> str:
    if not isinstance(config, dict):
        return ""
    template = str(config.get("loginBodyTemplate") or "")
    if not template:
        return ""
    patterns = (
        r'["\'](?:captcha|captchaCode|imageCode|imageCaptcha|verifyCode|verificationCode|validCode|code)["\']\s*:\s*["\']([A-Za-z0-9]{1,12})["\']',
        r'(?:captcha|captchaCode|imageCode|imageCaptcha|verifyCode|verificationCode|validCode|code)\s*=\s*["\']?([A-Za-z0-9]{1,12})["\']?',
    )
    for pattern in patterns:
        match = re.search(pattern, template, flags=re.I)
        if not match:
            continue
        value = match.group(1).strip()
        if value and "{{" not in value and "}}" not in value:
            return value
    return ""


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _clean_base_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Platform base URL must be an absolute http(s) URL.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Platform base URL cannot contain credentials, query parameters, or fragments.")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _environment_matches_target_url(environment_url: str, target_url: str) -> bool:
    try:
        environment = urlsplit(_clean_base_url(environment_url))
    except ValueError:
        return False
    target = urlsplit(target_url.strip())
    if target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password:
        return False
    if (environment.scheme, environment.netloc.lower()) != (target.scheme, target.netloc.lower()):
        return False
    environment_path = environment.path.rstrip("/")
    target_path = target.path.rstrip("/")
    return not environment_path or target_path == environment_path or target_path.startswith(f"{environment_path}/")


def _configured_http_target(
    *,
    target_id: str = "",
    base_url: str = "",
) -> tuple[str, dict[str, str], float]:
    raw_targets = os.getenv("AGENT_PLATFORM_TARGETS_JSON", "").strip()
    targets: dict[str, Any] = {}
    if raw_targets:
        try:
            parsed = json.loads(raw_targets)
        except json.JSONDecodeError as exc:
            raise RuntimeError("AGENT_PLATFORM_TARGETS_JSON must contain a JSON object.") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("AGENT_PLATFORM_TARGETS_JSON must contain a JSON object.")
        targets = parsed

    headers: dict[str, str] = {}
    configured_timeout: Any = os.getenv("PLATFORM_HTTP_TIMEOUT_SECONDS") or "360"
    selected_url = ""
    if target_id.strip():
        entry = targets.get(target_id.strip())
        if not isinstance(entry, dict):
            raise RuntimeError(f"Unknown platform_target_id: {target_id.strip()}")
        selected_url = str(entry.get("base_url") or entry.get("baseUrl") or "").strip()
        raw_headers = entry.get("headers") or {}
        if not isinstance(raw_headers, dict):
            raise RuntimeError(f"Platform target {target_id.strip()} headers must be an object.")
        headers = {
            str(key): str(value)
            for key, value in raw_headers.items()
            if str(key).strip() and str(value)
        }
        configured_timeout = entry.get("timeout_seconds", configured_timeout)
    elif base_url.strip():
        configured_default = os.getenv("PLATFORM_BASE_URL", "").strip()
        if not _truthy(os.getenv("AGENT_ALLOW_DYNAMIC_PLATFORM_URLS")) and (
            not configured_default or _clean_base_url(base_url) != _clean_base_url(configured_default)
        ):
            raise RuntimeError(
                "Dynamic platform URLs are disabled. Register this client in "
                "AGENT_PLATFORM_TARGETS_JSON or set AGENT_ALLOW_DYNAMIC_PLATFORM_URLS=true on a trusted LAN."
            )
        selected_url = base_url
    else:
        selected_url = os.getenv("PLATFORM_BASE_URL", "").strip()

    if not selected_url:
        raise RuntimeError(
            "No platform HTTP target is configured. Provide platform_target_id or configure PLATFORM_BASE_URL."
        )
    try:
        timeout = max(1.0, float(configured_timeout))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Platform HTTP timeout must be a number of seconds.") from exc
    cleaned_url = _clean_base_url(selected_url)
    parsed_url = urlsplit(cleaned_url)
    if (
        parsed_url.scheme != "https"
        and parsed_url.hostname not in {"127.0.0.1", "localhost", "::1"}
        and not _truthy(os.getenv("AGENT_ALLOW_INSECURE_PLATFORM_HTTP"))
    ):
        raise RuntimeError(
            "Remote platform callbacks must use HTTPS. Set AGENT_ALLOW_INSECURE_PLATFORM_HTTP=true "
            "only for an isolated trusted LAN."
        )
    return cleaned_url, headers, timeout


class PlatformHTTPGateway:
    """HTTP adapter to the platform's existing formal workspace contracts.

    Sensitive account values are returned only in ``PlatformRuntimeContext``;
    callers must keep that object in memory and never serialize it to Agent
    state.  API headers can only come from the server-side target registry.
    """

    def __init__(
        self,
        *,
        base_url: str,
        headers: dict[str, str] | None = None,
        timeout_seconds: float = 360,
    ) -> None:
        self.base_url = _clean_base_url(base_url)
        self._headers = dict(headers or {})
        self.timeout_seconds = max(1.0, float(timeout_seconds))

    @classmethod
    def from_environment(
        cls,
        *,
        target_id: str = "",
        base_url: str = "",
    ) -> "PlatformHTTPGateway":
        resolved_url, headers, timeout = _configured_http_target(
            target_id=target_id,
            base_url=base_url,
        )
        return cls(base_url=resolved_url, headers=headers, timeout_seconds=timeout)

    def _request_json_sync(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        data = None
        headers = {"Accept": "application/json", **self._headers}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            error_code = ""
            try:
                raw_error = exc.read().decode("utf-8", errors="replace")
                error_payload = json.loads(raw_error)
                error = error_payload.get("error") if isinstance(error_payload, dict) else None
                if isinstance(error, dict):
                    error_code = str(error.get("code") or "").strip()
                    message = str(error.get("message") or f"HTTP {exc.code}")
                else:
                    message = raw_error or f"HTTP {exc.code}"
            except (json.JSONDecodeError, AttributeError, TypeError):
                message = f"HTTP {exc.code}"
            if path.rstrip("/").endswith("/reveal"):
                code_label = f", platform code {error_code}" if error_code else ""
                message = (
                    f"account credential reveal returned HTTP {exc.code}{code_label}: {message[:400]}. "
                    "The platform did not release the selected account password/token, so the Agent "
                    "cannot reconstruct it locally. Verify the platform's protected-secret storage "
                    "and re-save the selected account credential before retrying Auto."
                )
            raise RuntimeError(f"Platform HTTP {method.upper()} {path} failed: {message[:800]}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(
                f"Platform HTTP {method.upper()} {path} failed: {type(exc).__name__}: {exc}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Platform HTTP {method.upper()} {path} returned non-JSON data.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"Platform HTTP {method.upper()} {path} returned a non-object payload.")
        return payload

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._request_json_sync,
            method,
            path,
            body=body,
            query=query,
        )

    async def list_projects(self) -> dict[str, Any]:
        return await self._request_json("GET", "/api/projects")

    async def get_project_structure(self, *, project_id: str) -> dict[str, Any]:
        payload = await self._request_json(
            "GET",
            f"/api/projects/{quote(project_id, safe='')}/workbench",
        )
        return {
            **payload,
            "productLines": payload.get("tree") or [],
        }

    async def create_ui_case(
        self,
        *,
        scenario_id: str,
        name: str,
        description: str = "",
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/api/scenarios/{quote(scenario_id, safe='')}/ui-cases",
            body={"name": name, "description": description},
        )

    async def save_ui_case_source(
        self,
        *,
        case_id: str,
        source: str,
        change_summary: str,
    ) -> dict[str, Any]:
        if not source.strip():
            raise ValueError("Generated UI case source must be non-empty.")
        return await self._request_json(
            "POST",
            f"/api/cases/{quote(case_id, safe='')}/versions",
            body={"content": source, "changeSummary": change_summary},
        )

    async def save_ui_case_definition(
        self,
        *,
        case_id: str,
        source: str,
        change_summary: str,
        name: str,
        description: str,
        precondition: str | None,
        steps: list[dict[str, str]],
        precondition_asset_version_id: str | None = None,
        case_type: str = "playwright-ui",
        auth_mode: str = "self_managed",
    ) -> dict[str, Any]:
        """Persist source and structured business steps in one platform version.

        The native report prefers the durable case-step definition when it is
        available.  This uses the platform's existing workbench-save contract
        and intentionally leaves the original definition untouched when the
        caller chooses not to provide steps.
        """

        if not source.strip():
            raise ValueError("Generated UI case source must be non-empty.")
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "steps": list(steps),
            "caseType": case_type,
            "authMode": auth_mode,
            "content": source,
            "changeSummary": change_summary,
        }
        # Omitting an unknown optional field lets the platform preserve the
        # existing value.  Sending an invented empty string/null here would
        # silently erase a real precondition or its dependency asset.
        if precondition is not None:
            body["precondition"] = precondition
        if precondition_asset_version_id is not None:
            body["preconditionAssetVersionId"] = precondition_asset_version_id
        return await self._request_json(
            "POST",
            f"/api/cases/{quote(case_id, safe='')}/workbench-save",
            body=body,
        )

    async def get_ui_case(self, *, case_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/api/cases/{quote(case_id, safe='')}")

    async def save_case_source(
        self,
        *,
        case_id: str,
        source: str,
        change_summary: str,
    ) -> dict[str, Any]:
        """Save a version for either a Playwright UI or Karate API case."""
        if not source.strip():
            raise ValueError("Generated case source must be non-empty.")
        return await self._request_json(
            "POST",
            f"/api/cases/{quote(case_id, safe='')}/versions",
            body={"content": source, "changeSummary": change_summary},
        )

    async def get_case(self, *, case_id: str) -> dict[str, Any]:
        """Read a persisted formal case without assuming its case type."""
        return await self.get_ui_case(case_id=case_id)

    async def get_workbench_case(
        self,
        *,
        project_id: str,
        case_id: str,
    ) -> dict[str, Any]:
        """Read an unsaved workbench shell that the formal case route hides."""
        payload = await self._request_json(
            "GET",
            f"/api/projects/{quote(project_id, safe='')}/workbench",
            query={"caseId": case_id},
        )
        selected = payload.get("selectedCase")
        if not isinstance(selected, dict):
            raise RuntimeError("Platform workbench response did not include the selected case.")
        return selected

    async def resolve_runtime_context(
        self,
        *,
        project_id: str,
        environment_id: str = "",
        account_id: str = "",
        target_url: str = "",
    ) -> PlatformRuntimeContext:
        workbench = await self._request_json(
            "GET",
            f"/api/projects/{quote(project_id, safe='')}/workbench",
        )
        environments = [item for item in workbench.get("environments") or [] if isinstance(item, dict)]
        requested_environment_id = (
            environment_id.strip()
            or str(workbench.get("defaultEnvironmentId") or "").strip()
        )
        selected_environment_id = requested_environment_id
        environment = next(
            (item for item in environments if str(item.get("id") or "") == selected_environment_id),
            None,
        )
        if environment is None:
            raise RuntimeError("Selected platform environment was not found in the project workbench.")

        environment_overridden = False
        if target_url.strip() and not _environment_matches_target_url(
            str(environment.get("baseUrl") or ""),
            target_url,
        ):
            matching_environment = next(
                (
                    item
                    for item in environments
                    if _environment_matches_target_url(str(item.get("baseUrl") or ""), target_url)
                ),
                None,
            )
            if matching_environment is None:
                raise RuntimeError(
                    "\u6d4b\u8bd5\u76ee\u6807\u5730\u5740\u4e0e\u6240\u9009\u5e73\u53f0\u73af\u5883\u4e0d\u4e00\u81f4\uff0c\u4e14\u5f53\u524d\u9879\u76ee\u4e2d\u6ca1\u6709 baseUrl \u5339\u914d\u7684\u73af\u5883\u3002"
                    "\u8bf7\u5148\u5728\u6d4b\u8bd5\u5e73\u53f0\u9009\u62e9\u6216\u521b\u5efa\u5339\u914d\u73af\u5883\u540e\u91cd\u8bd5 Auto\u3002"
                    f"\u6d4b\u8bd5\u76ee\u6807\uff1a{target_url}"
                )
            environment = matching_environment
            selected_environment_id = str(environment.get("id") or "").strip()
            environment_overridden = selected_environment_id != requested_environment_id

        selected_account_id = (
            ""
            if environment_overridden
            else account_id.strip()
        ) or str(environment.get("defaultAccountId") or "").strip()
        runtime_env = {"TEST_BASE_URL": str(environment.get("baseUrl") or "").strip()}
        if not runtime_env["TEST_BASE_URL"]:
            raise RuntimeError("Selected platform environment has no base URL.")

        if selected_account_id:
            accounts_payload = await self._request_json(
                "GET",
                f"/api/projects/{quote(project_id, safe='')}/accounts",
                query={"environmentId": selected_environment_id},
            )
            accounts = [item for item in accounts_payload.get("accounts") or [] if isinstance(item, dict)]
            account = next(
                (item for item in accounts if str(item.get("id") or "") == selected_account_id),
                None,
            )
            if account is None:
                raise RuntimeError("Selected platform account was not found in the selected environment.")
            if str(account.get("status") or "") != "active":
                raise RuntimeError("Selected platform account is disabled.")

            token_source = str(account.get("tokenSource") or "password_login").strip() or "password_login"
            runtime_env["TEST_AUTH_STRATEGY"] = (
                "manual_token" if token_source == "manual_token" else "password_login"
            )
            needed_fields = (
                ("manualToken", "cachedToken")
                if token_source == "manual_token"
                else ("password",)
            )
            fields = [
                name
                for name in needed_fields
                if isinstance(account.get(name), dict) and account[name].get("isSet") is True
            ]
            reveal: dict[str, Any] = {}
            if fields:
                reveal_payload = await self._request_json(
                    "POST",
                    f"/api/projects/{quote(project_id, safe='')}/accounts/"
                    f"{quote(selected_account_id, safe='')}/reveal",
                    body={"fields": fields},
                )
                if isinstance(reveal_payload.get("reveal"), dict):
                    reveal = reveal_payload["reveal"]
            username = str(account.get("username") or "").strip()
            password = str(reveal.get("password") or "")
            token = (
                str(reveal.get("manualToken") or reveal.get("cachedToken") or "")
                if token_source == "manual_token"
                else ""
            )
            if token_source != "manual_token":
                if not username:
                    raise RuntimeError("Platform account password login is not fully configured: username is missing.")
                if "password" not in fields:
                    raise RuntimeError("Platform account password login is not fully configured: password is missing.")
                if not password:
                    raise RuntimeError("Platform account password could not be revealed.")
            if username:
                runtime_env["TEST_USERNAME"] = username
            if password:
                runtime_env["TEST_PASSWORD"] = password
            if token:
                runtime_env["TEST_TOKEN"] = token
                runtime_env["TEST_AUTH_TOKEN"] = token
            if token_source != "manual_token":
                captcha = _literal_captcha_from_login_config(environment.get("loginConfig"))
                if captcha:
                    runtime_env["TEST_CAPTCHA"] = captcha

        return PlatformRuntimeContext(
            project_id=project_id,
            environment_id=selected_environment_id,
            account_id=selected_account_id,
            base_url=runtime_env["TEST_BASE_URL"],
            requested_environment_id=requested_environment_id,
            environment_overridden_by_target_url=environment_overridden,
            runtime_env=runtime_env,
        )

    async def verify_runtime_readiness(
        self,
        *,
        project_id: str,
        environment_id: str,
        case_id: str,
        case_version_id: str,
        account_id: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"caseId": case_id, "caseVersionId": case_version_id}
        if account_id:
            body["accountId"] = account_id
        return await self._request_json(
            "POST",
            f"/api/projects/{quote(project_id, safe='')}/environments/"
            f"{quote(environment_id, safe='')}/readiness-verifications",
            body=body,
        )

    async def start_case_run(
        self,
        *,
        case_id: str,
        environment_id: str,
        case_version_id: str,
        account_id: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "environmentId": environment_id,
            "caseVersionId": case_version_id,
        }
        if account_id:
            body["accountId"] = account_id
        return await self._request_json(
            "POST",
            f"/api/cases/{quote(case_id, safe='')}/runs",
            body=body,
        )

    async def get_case_run(self, *, run_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/api/case-runs/{quote(run_id, safe='')}")


def _tool_payload(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured

    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Platform MCP returned a non-JSON tool result.") from exc
        if isinstance(parsed, dict):
            return parsed
    raise RuntimeError("Platform MCP returned an empty or unsupported tool result.")


def _configured_args(value: str | None) -> list[str]:
    if not value or not value.strip():
        return ["exec", "tsx", "src/mcp/stdio.ts"]
    stripped = value.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RuntimeError("PLATFORM_MCP_ARGS must be a JSON array or command-line string.") from exc
        if (
            not isinstance(parsed, list)
            or not parsed
            or not all(isinstance(item, str) and item for item in parsed)
        ):
            raise RuntimeError("PLATFORM_MCP_ARGS JSON value must be a non-empty string array.")
        return list(parsed)
    return shlex.split(stripped, posix=os.name != "nt")


class PlatformMCPGateway:
    """Concrete stdio MCP adapter, initialized only when writeback is enabled."""

    def __init__(
        self,
        *,
        platform_root: str | Path | None = None,
        platform_base_url: str | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        configured_root = platform_root or os.getenv("PLATFORM_MCP_CWD")
        self.platform_root = (
            Path(configured_root).expanduser().resolve() if configured_root else None
        )
        self.platform_base_url = (
            platform_base_url
            or os.getenv("PLATFORM_BASE_URL")
            or "http://127.0.0.1:3000"
        )
        self.command = command or os.getenv("PLATFORM_MCP_COMMAND") or "pnpm"
        self.args = list(args) if args is not None else _configured_args(os.getenv("PLATFORM_MCP_ARGS"))
        configured_timeout = timeout_seconds or float(os.getenv("PLATFORM_MCP_TIMEOUT_SECONDS") or "30")
        self.timeout_seconds = max(1.0, float(configured_timeout))

    def _validate_configuration(self) -> Path:
        if self.platform_root is None:
            raise RuntimeError(
                "Platform writeback requires PLATFORM_MCP_CWD to point to the platform repository."
            )
        if not self.platform_root.is_dir():
            raise RuntimeError(f"Platform MCP working directory does not exist: {self.platform_root}")
        command_path = Path(self.command).expanduser()
        if not command_path.is_file() and shutil.which(self.command) is None:
            raise RuntimeError(f"Platform MCP command is not available: {self.command}")
        if self.args == ["exec", "tsx", "src/mcp/stdio.ts"]:
            entrypoint = self.platform_root / "src" / "mcp" / "stdio.ts"
            if not entrypoint.is_file():
                raise RuntimeError(f"Platform MCP entrypoint does not exist: {entrypoint}")
        return self.platform_root

    async def _call_tool_once(
        self,
        tool_name: str,
        arguments: dict[str, object],
    ) -> dict[str, Any]:
        try:
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client
        except ImportError as exc:
            raise RuntimeError(
                "Missing mcp Python client dependency. Run pip install -r requirements.txt first."
            ) from exc

        platform_root = self._validate_configuration()
        server = StdioServerParameters(
            command=self.command,
            args=self.args,
            cwd=str(platform_root),
            env={**os.environ, "PLATFORM_BASE_URL": self.platform_base_url},
        )
        with open(os.devnull, "w", encoding="utf-8") as errlog:
            async with stdio_client(server, errlog=errlog) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments)

        payload = _tool_payload(result)
        is_error = bool(
            getattr(result, "isError", False) or getattr(result, "is_error", False)
        )
        if is_error or "error" in payload:
            error = payload.get("error")
            if isinstance(error, dict):
                code = str(error.get("code") or "PLATFORM_MCP_ERROR")
                message = str(error.get("message") or "Platform MCP tool failed.")
                raise RuntimeError(f"{code}: {message}")
            raise RuntimeError("Platform MCP tool failed.")
        return payload

    async def _call_tool(self, tool_name: str, arguments: dict[str, object]) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(
                self._call_tool_once(tool_name, arguments),
                timeout=self.timeout_seconds,
            )
        except TimeoutError as exc:
            raise RuntimeError(
                f"Platform MCP tool {tool_name} timed out after {self.timeout_seconds:g} seconds."
            ) from exc

    async def create_ui_case(
        self,
        *,
        scenario_id: str,
        name: str,
        description: str = "",
    ) -> dict[str, Any]:
        arguments: dict[str, object] = {"scenarioId": scenario_id, "name": name}
        if description:
            arguments["description"] = description
        payload = await self._call_tool("create_ui_case", arguments)
        case = payload.get("case")
        if not isinstance(case, dict) or not str(case.get("id") or "").strip():
            raise RuntimeError("Platform MCP create_ui_case returned no case ID.")
        return payload

    async def list_projects(self) -> dict[str, Any]:
        return await self._call_tool("list_projects", {})

    async def get_project_structure(self, *, project_id: str) -> dict[str, Any]:
        return await self._call_tool("get_project_structure", {"projectId": project_id})

    async def save_ui_case_source(
        self,
        *,
        case_id: str,
        source: str,
        change_summary: str,
    ) -> dict[str, Any]:
        if not source.strip():
            raise ValueError("Generated UI case source must be non-empty.")
        return await self._call_tool(
            "save_ui_case_source",
            {
                "caseId": case_id,
                "source": source,
                "changeSummary": change_summary,
            },
        )

    async def get_ui_case(self, *, case_id: str) -> dict[str, Any]:
        return await self._call_tool("get_ui_case", {"caseId": case_id})

    async def save_case_source(
        self,
        *,
        case_id: str,
        source: str,
        change_summary: str,
    ) -> dict[str, Any]:
        return await self.save_ui_case_source(
            case_id=case_id,
            source=source,
            change_summary=change_summary,
        )

    async def get_case(self, *, case_id: str) -> dict[str, Any]:
        return await self.get_ui_case(case_id=case_id)

    async def get_workbench_case(
        self,
        *,
        project_id: str,
        case_id: str,
    ) -> dict[str, Any]:
        payload = await self.get_project_structure(project_id=project_id)
        product_lines = payload.get("productLines") or payload.get("tree") or []
        for product_line in product_lines:
            if not isinstance(product_line, dict):
                continue
            for scenario in product_line.get("scenarios") or []:
                if not isinstance(scenario, dict):
                    continue
                for test_case in scenario.get("cases") or []:
                    if isinstance(test_case, dict) and str(test_case.get("id") or "") == case_id:
                        return {
                            "project": payload.get("project") or {"id": project_id},
                            "productLine": product_line,
                            "scenario": scenario,
                            "case": test_case,
                            "latestVersion": None,
                            "versions": [],
                        }
        raise RuntimeError("Platform project structure did not include the selected case.")
