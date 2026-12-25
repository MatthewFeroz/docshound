import asyncio
import base64
import difflib
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx2 as httpx

from app.approved_documents import (
    ApprovedDocument,
    document_body_markdown,
    get_approved_document,
)
from app.config import get_settings
from app.database import DB_PATH, database_connection
from app.tools.github import configured_github_token

GITHUB_API = "https://api.github.com"
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PUBLISHED_STATUSES = ("created", "branch_ready")


class DocumentationPullRequestError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class StaleDocumentationPreviewError(DocumentationPullRequestError):
    def __init__(self):
        super().__init__(
            "The approved document changed after this preview was prepared. Refresh "
            "the preview, then publish again.",
            status_code=409,
        )


@dataclass(frozen=True)
class DocumentationChange:
    document_slug: str
    target_repo: str
    publish_repo: str | None
    base_branch: str
    branch_name: str
    file_path: str
    file_format: str
    detected_by: str
    edit_action: str
    content: str
    patch: str
    existing_sha: str | None
    status: str
    pr_number: int | None
    pr_url: str | None
    error: str | None
    created_at: str
    updated_at: str
    document_fingerprint: str | None = None


def document_fingerprint(document: ApprovedDocument) -> str:
    """Identify the approved revision that a preview's content was built from."""
    revision = json.dumps([document.title, document.summary, document.markdown])
    return hashlib.sha256(revision.encode("utf-8")).hexdigest()


def invalidate_documentation_preview(document: ApprovedDocument) -> None:
    """Discard an unpublished preview built from a different approved revision."""
    with _connect() as connection:
        connection.execute(
            """
            DELETE FROM documentation_changes
            WHERE document_slug = ?
                AND status NOT IN (?, ?)
                AND (document_fingerprint IS NULL OR document_fingerprint != ?)
            """,
            (document.slug, *PUBLISHED_STATUSES, document_fingerprint(document)),
        )


async def prepare_documentation_change(
    document: ApprovedDocument,
    *,
    target_repo: str,
    requested_path: str | None = None,
    edit_action: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> DocumentationChange:
    target_repo = _validate_repo(target_repo)
    token = get_settings().github_write_token or configured_github_token()
    async with _github_client(token, client) as github:
        repository = await _request_json(
            github,
            "GET",
            f"/repos/{target_repo}",
            target_repo=target_repo,
            operation="read_repository",
        )
        base_branch = str(repository.get("default_branch") or "main")
        tree = await _request_json(
            github,
            "GET",
            f"/repos/{target_repo}/git/trees/{quote(base_branch, safe='')}",
            params={"recursive": "1"},
            target_repo=target_repo,
            operation="read_repository",
        )
        tree_items = tree.get("tree") or []
        paths = {
            str(item.get("path")): item
            for item in tree_items
            if item.get("path") and item.get("type") == "blob"
        }
        file_path, file_format, detected_by = _choose_document_path(
            document,
            set(paths),
            requested_path,
        )
        existing_sha = None
        previous_content = ""
        if file_path in paths:
            existing_sha = str(paths[file_path].get("sha") or "") or None
            existing = await _request_json(
                github,
                "GET",
                f"/repos/{target_repo}/contents/{quote(file_path, safe='/')}",
                params={"ref": base_branch},
                target_repo=target_repo,
                operation="read_repository",
            )
            encoded = str(existing.get("content") or "").replace("\n", "")
            if encoded:
                previous_content = base64.b64decode(encoded).decode("utf-8")

    if edit_action == "no_change":
        raise DocumentationPullRequestError(
            "This finding is already documented and does not need a pull request."
        )
    if existing_sha and edit_action == "create_page":
        raise DocumentationPullRequestError(
            f"`{file_path}` already exists. Choose a new path or update that page."
        )
    if not existing_sha and edit_action == "update_page":
        raise DocumentationPullRequestError(
            f"The recommended page `{file_path}` does not exist in {target_repo}."
        )
    effective_action = "update_page" if existing_sha else "create_page"
    content = (
        _build_updated_document_content(previous_content, document)
        if effective_action == "update_page"
        else _build_document_content(document, file_format)
    )
    patch = _build_patch(file_path, previous_content, content)
    previous = get_documentation_change(document.slug)
    if previous and previous.target_repo != target_repo:
        previous = None
    branch_name = previous.branch_name if previous else _branch_name(document)
    # Keep the link to a pull request this preview will update when published.
    published = (
        previous if previous and previous.status in PUBLISHED_STATUSES else None
    )
    now = datetime.now(UTC).isoformat()
    change = DocumentationChange(
        document_slug=document.slug,
        target_repo=target_repo,
        publish_repo=None,
        base_branch=base_branch,
        branch_name=branch_name,
        file_path=file_path,
        file_format=file_format,
        detected_by=detected_by,
        edit_action=effective_action,
        content=content,
        patch=patch,
        existing_sha=existing_sha,
        status="preview_ready",
        pr_number=published.pr_number if published else None,
        pr_url=published.pr_url if published else None,
        error=None,
        created_at=now,
        updated_at=now,
        document_fingerprint=document_fingerprint(document),
    )
    save_documentation_change(change)
    return change


async def create_documentation_pull_request(
    document: ApprovedDocument,
    change: DocumentationChange,
    *,
    token: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> DocumentationChange:
    _require_current_revision(document, change)
    if change.status == "created" and change.pr_url:
        return change

    write_token = token or get_settings().github_write_token or configured_github_token()
    if not write_token:
        raise DocumentationPullRequestError(
            "Connect GitHub from the homepage before creating the pull request. "
            "DocsHound uses that one token for repository research and publishing."
        )

    try:
        async with _github_client(write_token, client) as github:
            repository = await _request_json(
                github,
                "GET",
                f"/repos/{change.target_repo}",
                target_repo=change.target_repo,
                operation="read_repository",
            )
            publish_repo = await _resolve_publish_repository(
                github,
                change.target_repo,
                repository,
            )
            change = replace(
                change,
                publish_repo=publish_repo,
                error=None,
                updated_at=datetime.now(UTC).isoformat(),
            )
            _save_if_current(document, change)
            base_ref = await _request_json(
                github,
                "GET",
                f"/repos/{change.target_repo}/git/ref/heads/{quote(change.base_branch, safe='')}",
                target_repo=change.target_repo,
                operation="read_base_branch",
            )
            base_sha = str((base_ref.get("object") or {}).get("sha") or "")
            if not base_sha:
                raise DocumentationPullRequestError(
                    f"Could not resolve the {change.base_branch} branch."
                )

            branch_already_exists = False
            try:
                await _request_json(
                    github,
                    "POST",
                    f"/repos/{publish_repo}/git/refs",
                    json_body={
                        "ref": f"refs/heads/{change.branch_name}",
                        "sha": base_sha,
                    },
                    target_repo=publish_repo,
                    operation="create_branch",
                )
            except DocumentationPullRequestError as exc:
                if exc.status_code != 422:
                    raise
                branch_already_exists = True
                await _request_json(
                    github,
                    "GET",
                    f"/repos/{publish_repo}/git/ref/heads/{quote(change.branch_name, safe='')}",
                    target_repo=publish_repo,
                    operation="read_branch",
                )

            branch_file_sha = change.existing_sha
            branch_content: str | None = None
            if branch_already_exists:
                branch_file_sha = None
                response = await github.get(
                    f"/repos/{publish_repo}/contents/{quote(change.file_path, safe='/')}",
                    params={"ref": change.branch_name},
                )
                if response.status_code == 200:
                    branch_file = response.json()
                    branch_file_sha = str(branch_file.get("sha") or "") or None
                    encoded = str(branch_file.get("content") or "").replace("\n", "")
                    if encoded:
                        branch_content = base64.b64decode(encoded).decode("utf-8")
                elif response.status_code != 404:
                    await _raise_for_github_response(
                        response,
                        target_repo=publish_repo,
                        operation="read_branch_file",
                    )

            content_payload: dict[str, object] = {
                "message": f"docs: {document.title}",
                "content": base64.b64encode(change.content.encode("utf-8")).decode(
                    "ascii"
                ),
                "branch": change.branch_name,
            }
            if branch_file_sha:
                content_payload["sha"] = branch_file_sha
            if branch_content != change.content:
                # The approval can change while the GitHub requests above run.
                _require_current_revision(
                    get_approved_document(document.slug) or document, change
                )
                await _request_json(
                    github,
                    "PUT",
                    f"/repos/{publish_repo}/contents/{quote(change.file_path, safe='/')}",
                    json_body=content_payload,
                    target_repo=publish_repo,
                    operation="write_contents",
                )

            owner = publish_repo.split("/", 1)[0]
            pr_payload = {
                "title": f"docs: {document.title}",
                "head": f"{owner}:{change.branch_name}",
                "base": change.base_branch,
                "body": _pull_request_body(document, change),
            }
            try:
                pull_request = await _request_json(
                    github,
                    "POST",
                    f"/repos/{change.target_repo}/pulls",
                    json_body=pr_payload,
                    target_repo=change.target_repo,
                    operation="create_pull_request",
                )
            except DocumentationPullRequestError as exc:
                if exc.status_code != 422:
                    if (
                        exc.status_code in {403, 404}
                        and publish_repo != change.target_repo
                    ):
                        branch_ready = replace(
                            change,
                            status="branch_ready",
                            pr_url=_upstream_pull_request_url(change, owner),
                            error=(
                                "The documentation branch is ready in "
                                f"{publish_repo}. GitHub requires you to confirm the "
                                "upstream pull request in the browser."
                            ),
                            updated_at=datetime.now(UTC).isoformat(),
                        )
                        save_documentation_change(branch_ready)
                        return branch_ready
                    raise
                existing = await _request_json(
                    github,
                    "GET",
                    f"/repos/{change.target_repo}/pulls",
                    params={
                        "state": "open",
                        "head": f"{owner}:{change.branch_name}",
                    },
                    target_repo=change.target_repo,
                    operation="find_pull_request",
                )
                if not isinstance(existing, list) or not existing:
                    raise
                pull_request = existing[0]

        completed = replace(
            change,
            status="created",
            pr_number=int(pull_request["number"]),
            pr_url=str(pull_request["html_url"]),
            error=None,
            updated_at=datetime.now(UTC).isoformat(),
        )
        save_documentation_change(completed)
        return completed
    except DocumentationPullRequestError as exc:
        failed = replace(
            change,
            status="failed",
            error=str(exc),
            updated_at=datetime.now(UTC).isoformat(),
        )
        _save_if_current(document, failed)
        raise


def _require_current_revision(
    document: ApprovedDocument,
    change: DocumentationChange,
) -> None:
    if change.document_fingerprint != document_fingerprint(document):
        raise StaleDocumentationPreviewError()


def _save_if_current(document: ApprovedDocument, change: DocumentationChange) -> None:
    """Save unpublished state unless a newer approval has discarded its preview."""
    current = get_approved_document(document.slug) or document
    if change.document_fingerprint == document_fingerprint(current):
        save_documentation_change(change)


def get_documentation_change(document_slug: str) -> DocumentationChange | None:
    with _connect() as connection:
        row = connection.execute(
            "SELECT * FROM documentation_changes WHERE document_slug = ?",
            (document_slug,),
        ).fetchone()
    return _change_from_row(row) if row else None


def save_documentation_change(change: DocumentationChange) -> None:
    with _connect() as connection:
        connection.execute(
            """
            INSERT INTO documentation_changes (
                document_slug, target_repo, publish_repo, base_branch, branch_name,
                file_path, file_format, detected_by, edit_action, content, patch,
                existing_sha, status, pr_number, pr_url, error, created_at, updated_at,
                document_fingerprint
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(document_slug) DO UPDATE SET
                target_repo = excluded.target_repo,
                publish_repo = excluded.publish_repo,
                base_branch = excluded.base_branch,
                branch_name = excluded.branch_name,
                file_path = excluded.file_path,
                file_format = excluded.file_format,
                detected_by = excluded.detected_by,
                edit_action = excluded.edit_action,
                content = excluded.content,
                patch = excluded.patch,
                existing_sha = excluded.existing_sha,
                status = excluded.status,
                pr_number = excluded.pr_number,
                pr_url = excluded.pr_url,
                error = excluded.error,
                updated_at = excluded.updated_at,
                document_fingerprint = excluded.document_fingerprint
            """,
            (
                change.document_slug,
                change.target_repo,
                change.publish_repo,
                change.base_branch,
                change.branch_name,
                change.file_path,
                change.file_format,
                change.detected_by,
                change.edit_action,
                change.content,
                change.patch,
                change.existing_sha,
                change.status,
                change.pr_number,
                change.pr_url,
                change.error,
                change.created_at,
                change.updated_at,
                change.document_fingerprint,
            ),
        )


def write_enabled() -> bool:
    return bool(get_settings().github_write_token or configured_github_token())


def _choose_document_path(
    document: ApprovedDocument,
    paths: set[str],
    requested_path: str | None,
) -> tuple[str, str, str]:
    if requested_path and requested_path.strip():
        path = _validate_path(requested_path)
        extension = PurePosixPath(path).suffix.lower()
        return path, "mdx" if extension == ".mdx" else "markdown", "manual path"

    configs = sorted(
        (
            path
            for path in paths
            if PurePosixPath(path).name in {"docs.json", "mint.json"}
        ),
        key=lambda path: (path.count("/"), len(path)),
    )
    slug = _slugify(document.title)
    if configs:
        config_parent = str(PurePosixPath(configs[0]).parent)
        root = "" if config_parent == "." else f"{config_parent}/"
        existing_directories = {path.rsplit("/", 1)[0] for path in paths if "/" in path}
        directory = next(
            (
                f"{root}{candidate}".rstrip("/")
                for candidate in ("guides", "documentation", "reference")
                if f"{root}{candidate}".rstrip("/") in existing_directories
            ),
            f"{root}guides".rstrip("/"),
        )
        return f"{directory}/{slug}.mdx", "mdx", configs[0]

    docusaurus = next(
        (
            path
            for path in paths
            if PurePosixPath(path).name.startswith("docusaurus.config")
        ),
        None,
    )
    if docusaurus:
        parent = str(PurePosixPath(docusaurus).parent)
        root = "" if parent == "." else f"{parent}/"
        return f"{root}docs/{slug}.mdx", "mdx", docusaurus

    mkdocs = next(
        (
            path
            for path in paths
            if PurePosixPath(path).name in {"mkdocs.yml", "mkdocs.yaml"}
        ),
        None,
    )
    if mkdocs:
        parent = str(PurePosixPath(mkdocs).parent)
        root = "" if parent == "." else f"{parent}/"
        return f"{root}docs/{slug}.md", "markdown", mkdocs

    if any(path.startswith("docs/") for path in paths):
        return f"docs/{slug}.md", "markdown", "docs directory"
    if any(path.startswith("documentation/") for path in paths):
        return f"documentation/{slug}.md", "markdown", "documentation directory"
    return f"docs/{slug}.md", "markdown", "default docs directory"


def _build_document_content(document: ApprovedDocument, file_format: str) -> str:
    body = document_body_markdown(document.markdown).strip()
    if file_format == "mdx":
        title = _yaml_string(document.title)
        summary = _yaml_string(document.summary)
        body = f"---\ntitle: {title}\ndescription: {summary}\n---\n\n{body}"
    return f"{body.rstrip()}\n"


def _build_updated_document_content(
    previous_content: str,
    document: ApprovedDocument,
) -> str:
    """Append a focused section while preserving every existing page byte above it."""
    addition = document_body_markdown(document.markdown).strip()
    addition = re.sub(
        r"^#\s+.+?\s*$",
        f"## {document.title}",
        addition,
        count=1,
        flags=re.M,
    )
    if not re.match(r"^#{2,6}\s+", addition):
        addition = f"## {document.title}\n\n{addition}"
    if addition in previous_content:
        return (
            previous_content
            if previous_content.endswith("\n")
            else f"{previous_content}\n"
        )
    return f"{previous_content.rstrip()}\n\n{addition.rstrip()}\n"


def _build_patch(file_path: str, previous: str, content: str) -> str:
    from_name = f"a/{file_path}" if previous else "/dev/null"
    return "".join(
        difflib.unified_diff(
            previous.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=from_name,
            tofile=f"b/{file_path}",
        )
    )


def _pull_request_body(document: ApprovedDocument, change: DocumentationChange) -> str:
    source_lines = []
    for source in document.source_issues:
        kind = "Merged PR" if source.get("kind") == "pull_request" else "Issue"
        source_lines.append(
            f"- [{kind} #{source['number']}: {source['title']}]({source['url']})"
        )
    sources = "\n".join(source_lines) or "- No linked repository sources."
    return (
        "## Documentation update\n\n"
        f"{('Updates' if change.edit_action == 'update_page' else 'Adds')} "
        f"`{change.file_path}` from an approved DocsHound finding.\n\n"
        f"{document.summary}\n\n"
        "## Evidence\n\n"
        f"{sources}\n\n"
        "## Review\n\n"
        "- [ ] Confirm the technical details\n"
        "- [ ] Confirm the page location and navigation\n"
        "- [ ] Merge when the documentation preview is ready\n"
    )


def _branch_name(document: ApprovedDocument) -> str:
    title = _slugify(document.title)[:38]
    return f"docshound/{title}-{document.run_id[:8]}-{document.gap_index + 1}"


def _upstream_pull_request_url(change: DocumentationChange, owner: str) -> str:
    base = quote(change.base_branch, safe="")
    head = quote(f"{owner}:{change.branch_name}", safe=":/")
    return f"https://github.com/{change.target_repo}/compare/{base}...{head}?expand=1"


def _validate_repo(repo: str) -> str:
    cleaned = repo.strip()
    if not REPO_PATTERN.fullmatch(cleaned):
        raise DocumentationPullRequestError(
            "Enter the target repository as owner/repository."
        )
    return cleaned


def _validate_path(path: str) -> str:
    cleaned = path.strip().lstrip("/")
    pure = PurePosixPath(cleaned)
    if not cleaned or ".." in pure.parts or pure.suffix.lower() not in {".md", ".mdx"}:
        raise DocumentationPullRequestError(
            "The documentation path must be a repository-relative .md or .mdx file."
        )
    return str(pure)


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "documentation"


def _yaml_string(value: str) -> str:
    compact = " ".join(value.split())
    return json.dumps(compact, ensure_ascii=False)


async def _resolve_publish_repository(
    github: httpx.AsyncClient,
    target_repo: str,
    repository: dict,
) -> str:
    permissions = repository.get("permissions") or {}
    if permissions.get("push") is True:
        return str(repository.get("full_name") or target_repo)

    account_payload = await _request_json(
        github,
        "GET",
        "/user",
        target_repo=target_repo,
        operation="identify_account",
    )
    account = str(account_payload.get("login") or "the connected GitHub account")
    suggested_repo = await _find_writable_fork(github, target_repo, account)
    if suggested_repo:
        return suggested_repo

    candidate = f"{account}/{target_repo.split('/', 1)[1]}"
    response = await github.post(
        f"/repos/{target_repo}/forks",
        json={"default_branch_only": True},
    )
    if response.status_code >= 400 and response.status_code != 422:
        detail = _response_detail(response)
        raise DocumentationPullRequestError(
            f"DocsHound could not create a fork of {target_repo} for {account} "
            f"({response.status_code}: {detail}). Create the fork once on GitHub or "
            "reconnect a token that permits fork creation; DocsHound will detect and "
            "reuse it automatically on the next attempt. No branch was created.",
            status_code=response.status_code,
        )

    payload = response.json() if response.content else {}
    candidate = str(payload.get("full_name") or candidate)
    if _is_writable_related_fork(payload, target_repo):
        return candidate

    for _attempt in range(12):
        fork_response = await github.get(f"/repos/{candidate}")
        if fork_response.status_code == 200:
            fork_payload = fork_response.json()
            if _is_writable_related_fork(fork_payload, target_repo):
                return str(fork_payload.get("full_name") or candidate)
        await asyncio.sleep(0.5)

    raise DocumentationPullRequestError(
        f"GitHub is still preparing the fork of {target_repo} at {candidate}. Wait "
        "a moment and click publish again; DocsHound will reuse the fork without "
        "creating another one. No branch was created."
    )


async def _find_writable_fork(
    github: httpx.AsyncClient,
    target_repo: str,
    account: str,
) -> str | None:
    repo_name = target_repo.split("/", 1)[1]
    candidate = f"{account}/{repo_name}"
    if candidate.lower() == target_repo.lower():
        return None

    response = await github.get(f"/repos/{candidate}")
    if response.status_code != 200:
        return None
    payload = response.json()
    if _is_writable_related_fork(payload, target_repo):
        return str(payload.get("full_name") or candidate)
    return None


def _is_writable_related_fork(payload: dict, target_repo: str) -> bool:
    permissions = payload.get("permissions") or {}
    related_repositories = {
        str((payload.get(relation) or {}).get("full_name") or "").lower()
        for relation in ("parent", "source")
    }
    return (
        payload.get("fork") is True
        and permissions.get("push") is True
        and target_repo.lower() in related_repositories
    )


def _response_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:160] or "request failed"
    if isinstance(payload, dict) and payload.get("message"):
        return str(payload["message"])
    return "request failed"


@asynccontextmanager
async def _github_client(token: str | None, client: httpx.AsyncClient | None):
    if client is not None:
        yield client
        return
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "docshound",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(
        base_url=GITHUB_API,
        headers=headers,
        timeout=25,
    ) as github:
        yield github


async def _request_json(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json_body: dict[str, object] | None = None,
    target_repo: str | None = None,
    operation: str | None = None,
):
    response = await client.request(method, path, params=params, json=json_body)
    if response.status_code >= 400:
        await _raise_for_github_response(
            response,
            target_repo=target_repo,
            operation=operation,
        )
    if response.status_code == 204 or not response.content:
        return {}
    return response.json()


async def _raise_for_github_response(
    response: httpx.Response,
    *,
    target_repo: str | None = None,
    operation: str | None = None,
) -> None:
    try:
        payload = response.json()
        detail = payload.get("message") if isinstance(payload, dict) else None
    except ValueError:
        detail = response.text[:240]

    repository = target_repo or "the destination repository"
    if response.status_code == 401:
        message = (
            "GitHub rejected the connected token. Reconnect GitHub from the "
            "homepage, then refresh this preview. The token is held only in the "
            "local backend process and may have expired or been revoked."
        )
    elif (
        response.status_code == 403
        and response.headers.get("x-ratelimit-remaining") == "0"
    ):
        reset_at = response.headers.get("x-ratelimit-reset")
        reset_copy = f" after reset time {reset_at}" if reset_at else " later"
        message = (
            f"GitHub rate-limited DocsHound while publishing to {repository}. "
            f"Wait until the limit resets{reset_copy}, then try again. The prepared "
            "documentation change is still available."
        )
    elif operation in {"create_branch", "write_contents"} and response.status_code in {
        403,
        404,
    }:
        message = (
            f"GitHub blocked DocsHound from writing documentation to {repository}. "
            "Reconnect a token that includes this repository and grants Contents: "
            "read/write, then try again. No pull request was created."
        )
    elif operation == "create_pull_request" and response.status_code in {403, 404}:
        message = (
            f"The documentation branch was prepared in {repository}, but GitHub "
            "blocked pull-request creation. Reconnect a token that includes this "
            "repository and grants Pull requests: read/write, then click Create "
            "documentation PR again. DocsHound will reuse the existing branch."
        )
    elif operation == "read_repository" and response.status_code == 404:
        message = (
            f"DocsHound could not access {repository}. Confirm the repository is "
            "entered as owner/repository and that the connected token includes it. "
            "For a fine-grained token, add the repository under Repository access, "
            "then reconnect GitHub."
        )
    elif operation == "read_base_branch" and response.status_code == 404:
        message = (
            f"DocsHound could not find the configured base branch in {repository}. "
            "Refresh the preview so DocsHound can detect the repository's current "
            "default branch before trying again."
        )
    elif response.status_code == 403:
        message = (
            f"GitHub denied the request for {repository}. Confirm the connected token "
            "includes this repository and grants Contents: read/write and Pull "
            "requests: read/write, then reconnect GitHub and try again."
        )
    else:
        message = (
            f"GitHub could not complete the request for {repository} "
            f"({response.status_code}: {detail or 'request failed'}). The prepared "
            "documentation change is still available; verify the destination and "
            "retry."
        )
    raise DocumentationPullRequestError(
        message,
        status_code=response.status_code,
    )


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    with database_connection(
        DB_PATH,
        timeout=10,
        write_ahead_log=True,
    ) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS documentation_changes (
                document_slug TEXT PRIMARY KEY,
                target_repo TEXT NOT NULL,
                publish_repo TEXT,
                base_branch TEXT NOT NULL,
                branch_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_format TEXT NOT NULL,
                detected_by TEXT NOT NULL,
                edit_action TEXT NOT NULL DEFAULT 'create_page',
                content TEXT NOT NULL,
                patch TEXT NOT NULL,
                existing_sha TEXT,
                status TEXT NOT NULL,
                pr_number INTEGER,
                pr_url TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                document_fingerprint TEXT
            )
            """
        )
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(documentation_changes)")
        }
        if "edit_action" not in columns:
            connection.execute(
                "ALTER TABLE documentation_changes "
                "ADD COLUMN edit_action TEXT NOT NULL DEFAULT 'create_page'"
            )
        if "publish_repo" not in columns:
            connection.execute(
                "ALTER TABLE documentation_changes ADD COLUMN publish_repo TEXT"
            )
        if "document_fingerprint" not in columns:
            connection.execute(
                "ALTER TABLE documentation_changes ADD COLUMN document_fingerprint TEXT"
            )
        yield connection


def _change_from_row(row: sqlite3.Row) -> DocumentationChange:
    return DocumentationChange(
        document_slug=row["document_slug"],
        target_repo=row["target_repo"],
        publish_repo=row["publish_repo"],
        base_branch=row["base_branch"],
        branch_name=row["branch_name"],
        file_path=row["file_path"],
        file_format=row["file_format"],
        detected_by=row["detected_by"],
        edit_action=row["edit_action"],
        content=row["content"],
        patch=row["patch"],
        existing_sha=row["existing_sha"],
        status=row["status"],
        pr_number=row["pr_number"],
        pr_url=row["pr_url"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        document_fingerprint=row["document_fingerprint"],
    )
