from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from oap import validate as oap_validate

from loro_agent.agent_profiles.digest import profile_digest, spec_digest
from loro_agent.agent_profiles.errors import ProfileError
from loro_agent.agent_profiles.models import AgentProfileModel
from loro_agent.config import AgentProfilesConfig, SafetyConfig
from loro_agent.data_protection import DataProtectionEngine

TrustLabel = Literal["managed", "user", "project", "imported"]
_FILES = ("*.agent.yaml", "*.agent.yml", "*.agent.json", "*.agent.md")


class _StringSafeLoader(yaml.SafeLoader):
    pass


for key, resolvers in list(_StringSafeLoader.yaml_implicit_resolvers.items()):
    _StringSafeLoader.yaml_implicit_resolvers[key] = [
        item for item in resolvers if item[0] != "tag:yaml.org,2002:timestamp"
    ]
for _first in "yYnNoO":
    _StringSafeLoader.yaml_implicit_resolvers.pop(_first, None)


def _unique_mapping(loader: _StringSafeLoader, node: yaml.MappingNode) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=False)
        if key in result:
            raise ProfileError(f"Duplicate YAML key: {key}")
        result[key] = loader.construct_object(value_node, deep=True)
    return result


_StringSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


@dataclass(frozen=True)
class ResolvedProfile:
    document: AgentProfileModel
    source_path: Path
    trust: TrustLabel
    spec_digest: str
    profile_digest: str
    warnings: tuple[str, ...] = ()
    lineage: tuple[str, ...] = ()
    layers: tuple[AgentProfileModel, ...] = ()
    available_profiles: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveredProfile:
    name: str
    revision: int
    description: str
    source_path: Path
    trust: TrustLabel
    shadowed: tuple[Path, ...] = ()


class AgentProfileRegistry:
    def __init__(
        self,
        config: AgentProfilesConfig,
        *,
        cwd: Path | None = None,
        safety: SafetyConfig | None = None,
    ) -> None:
        self.config = config
        self.cwd = (cwd or Path.cwd()).resolve()
        self.protection = DataProtectionEngine(safety or SafetyConfig())

    def _roots(self) -> list[tuple[TrustLabel, Path]]:
        roots: list[tuple[TrustLabel, Path]] = []
        roots.extend(("managed", Path(item).expanduser()) for item in self.config.managed_paths)
        if self.config.allow_user:
            roots.extend(("user", Path(item).expanduser()) for item in self.config.user_paths)
        if self.config.allow_project:
            roots.extend(("project", self.cwd / item) for item in self.config.project_paths)
        return roots

    def discover(self) -> list[DiscoveredProfile]:
        if not self.config.enabled:
            return []
        selected: dict[str, DiscoveredProfile] = {}
        seen_in_root: dict[tuple[Path, str], Path] = {}
        shadowed: dict[str, list[Path]] = {}
        count = 0
        for trust, root in self._roots():
            if not root.exists():
                continue
            root = root.resolve()
            for pattern in _FILES:
                for path in sorted(root.glob(pattern)):
                    count += 1
                    if count > self.config.max_profiles:
                        raise ProfileError("Agent profile count exceeds managed limit.")
                    if path.is_symlink():
                        raise ProfileError(f"Agent profile files cannot be symlinks: {path}")
                    _contained(root, path)
                    document = _load_document(path, self.config.max_bytes, metadata_only=True)
                    metadata = AgentProfileModel.model_validate(document).metadata
                    key = (root, metadata.name)
                    if key in seen_in_root:
                        raise ProfileError(
                            f"Agent profile name collision for {metadata.name}: "
                            f"{seen_in_root[key]} and {path}"
                        )
                    seen_in_root[key] = path
                    if metadata.name in selected:
                        shadowed.setdefault(metadata.name, []).append(
                            selected[metadata.name].source_path
                        )
                    selected[metadata.name] = DiscoveredProfile(
                        name=metadata.name,
                        revision=metadata.revision,
                        description=metadata.description,
                        source_path=path,
                        trust=trust,
                    )
        return sorted(
            (
                DiscoveredProfile(**{**item.__dict__, "shadowed": tuple(shadowed.get(name, []))})
                for name, item in selected.items()
            ),
            key=lambda item: item.name,
        )

    def get(self, name: str) -> DiscoveredProfile:
        found = next((item for item in self.discover() if item.name == name), None)
        if found is None:
            raise ProfileError(f"Agent profile not found: {name}")
        return found

    def load(self, name: str) -> ResolvedProfile:
        return self._load_composed(name, stack=())

    def _load_composed(self, name: str, stack: tuple[str, ...]) -> ResolvedProfile:
        if name in stack:
            raise ProfileError("Agent profile inheritance cycle: " + " -> ".join((*stack, name)))
        if len(stack) >= self.config.max_reference_depth:
            raise ProfileError("Agent profile inheritance exceeds managed depth limit.")
        metadata = self.get(name)
        raw = _load_document(metadata.source_path, self.config.max_bytes)
        decision = self.protection.evaluate(
            json.dumps(raw, sort_keys=True, ensure_ascii=False), "agent_profile"
        )
        if decision.findings:
            kinds = ", ".join(sorted({item.kind for item in decision.findings}))
            raise ProfileError(f"Agent profile contains literal secret material: {kinds}")
        raw.get("metadata", {}).pop("trust", None)
        document = AgentProfileModel.model_validate(raw)
        parents = [self._load_composed(parent, (*stack, name)) for parent in document.extends]
        composed_raw: dict[str, Any] = {}
        lineage: list[str] = []
        layers: list[AgentProfileModel] = []
        inherited_warnings: list[str] = []
        for parent in parents:
            composed_raw = _deep_merge(
                composed_raw,
                parent.document.model_dump(mode="json", by_alias=True, exclude_none=True),
            )
            lineage.extend(parent.lineage)
            layers.extend(parent.layers)
            inherited_warnings.extend(parent.warnings)
        composed_raw = _deep_merge(composed_raw, raw)
        composed_raw["extends"] = list(document.extends)
        composed_raw["metadata"] = document.metadata.model_dump(mode="json", exclude_none=True)
        leaf_source = raw.get("canonical_source")
        document = AgentProfileModel.model_validate(composed_raw)
        if parents and isinstance(leaf_source, dict):
            # Digests cover authored content only (OAP SPEC 2.2, no filled-in defaults). A
            # composed profile hashes its parents' authored documents merged under its own,
            # so a parent that gains authority still changes the child's digest.
            merged: dict[str, Any] = {}
            for parent in parents:
                merged = _deep_merge(merged, parent.document.canonical_source or {})
            merged = _deep_merge(merged, leaf_source)
            merged["extends"] = deepcopy(leaf_source.get("extends", []))
            merged["metadata"] = deepcopy(leaf_source.get("metadata", {}))
            document.canonical_source = merged
        warnings = tuple(
            [*inherited_warnings, *(f"shadowed profile: {path}" for path in metadata.shadowed)]
        )
        ordered_lineage = tuple(dict.fromkeys((*lineage, name)))
        return ResolvedProfile(
            document=document,
            source_path=metadata.source_path,
            trust=metadata.trust,
            spec_digest=spec_digest(document),
            profile_digest=profile_digest(document),
            warnings=warnings,
            lineage=ordered_lineage,
            layers=tuple((*layers, AgentProfileModel.model_validate(raw))),
            available_profiles=tuple(item.name for item in self.discover()),
        )


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def load_path(path: Path, *, max_bytes: int = 1_000_000) -> AgentProfileModel:
    return AgentProfileModel.model_validate(_load_document(path, max_bytes))


def _load_document(path: Path, max_bytes: int, *, metadata_only: bool = False) -> dict[str, Any]:
    content = path.read_bytes()
    if len(content) > max_bytes:
        raise ProfileError(f"Agent profile exceeds managed size limit: {path}")
    text = content.decode("utf-8")
    if path.name.endswith(".agent.json"):
        value = json.loads(text, object_pairs_hook=_unique_json_object)
    elif path.name.endswith(".agent.md"):
        value = _markdown_document(text)
    else:
        _reject_aliases(text)
        value = _safe_load(text)
    if not isinstance(value, dict):
        raise ProfileError(f"Agent profile must be an object: {path}")
    if value.get("oap") and value.get("kind") == "AgentProfile" and "apiVersion" not in value:
        value = _canonical_to_internal(value, path)
    if metadata_only:
        return {"metadata": value.get("metadata", {}), "spec": {}}
    return value


def _canonical_to_internal(value: dict[str, Any], path: Path) -> dict[str, Any]:
    """Validate canonical OAP and project it into Loro's stable runtime model."""
    schema = oap_validate.load_schema("agent-profile.schema.json")
    errors = sorted(
        oap_validate.Draft202012Validator(schema).iter_errors(value),
        key=lambda error: list(error.absolute_path),
    )
    report = oap_validate.Report(path)
    oap_validate.check_version(value, report)
    oap_validate.check_secrets(value, report)
    oap_validate.check_mcp_refs(value, report)
    oap_validate.check_paths(value, report)
    oap_validate.check_variables(value, report)
    oap_validate.check_state_ids(value, report)
    oap_validate.check_history(value, report)
    if errors or report.errors:
        details = [error.message for error in errors] + report.errors
        raise ProfileError("Invalid OAP profile: " + "; ".join(details))

    projected = deepcopy(value)
    projected["canonical_source"] = deepcopy(value)
    projected["apiVersion"] = "oap/v1"
    projected.pop("oap", None)
    role = projected.get("spec", {}).get("role", {})
    if isinstance(role.get("persona"), dict):
        persona = role["persona"]
        role["persona"] = "; ".join(str(item) for item in persona.values() if item)
    tools = projected.get("spec", {}).get("tools", {})
    for key in ("mcp_servers", "skills"):
        if isinstance(tools.get(key), list):
            tools[key] = [
                item.get("name") if isinstance(item, dict) else item for item in tools[key]
            ]
    model = projected.get("spec", {}).get("model", {})
    if isinstance(model.get("fallbacks"), list):
        model["fallbacks"] = [
            f"{item.get('provider')}/{item.get('id')}" if isinstance(item, dict) else item
            for item in model["fallbacks"]
        ]
    memory = projected.get("spec", {}).get("memory", {})
    if isinstance(memory.get("stores"), list):
        store_names = []
        for item in memory["stores"]:
            kind = item.get("kind") if isinstance(item, dict) else item
            if kind == "oap-state":
                store_names.append("oap-state")
            elif kind in {"loro-shared", "shared"}:
                store_names.append("shared")
            else:
                store_names.append("local")
        memory["stores"] = list(dict.fromkeys(store_names))
    permissions = projected.get("spec", {}).get("permissions", {})
    if permissions.get("network") is not None:
        permissions["web"] = permissions["network"]
    filesystem = permissions.get("filesystem") or {}
    if isinstance(filesystem, dict):
        roots = filesystem.get("write_roots") or filesystem.get("read_roots") or []
        permissions["workspace_roots"] = list(roots)
    runtime = projected.get("spec", {}).get("runtime", {})
    if isinstance(runtime.get("subagents"), dict):
        subagents = runtime["subagents"]
        runtime["subagents"] = list(subagents.get("allow") or [])
        runtime["max_subagent_depth"] = subagents.get("max_depth")
    lifecycle = projected.get("spec", {}).pop("lifecycle", {})
    projected["spec"]["writeback"] = lifecycle.get("writeback", "propose")
    projected["extends"] = [
        item.get("name") if isinstance(item, dict) else item
        for item in projected.get("extends", [])
    ]
    state = projected.get("state") or {}
    if isinstance(state, dict):
        entries = []
        if state.get("summary"):
            entries.append({"id": "summary", "content": state["summary"], "pinned": True})
        for collection in ("facts", "preferences"):
            for item in state.get(collection) or []:
                entries.append(
                    {
                        "id": item["id"],
                        "content": item["text"],
                        "pinned": item.get("pinned", False),
                    }
                )
        projected["state"] = entries
    projected["history"] = []
    return projected


def _markdown_document(text: str) -> dict[str, Any]:
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", text, re.DOTALL)
    if not match:
        raise ProfileError("Markdown agent profile requires YAML frontmatter.")
    _reject_aliases(match.group(1))
    value = _safe_load(match.group(1)) or {}
    if not isinstance(value, dict):
        raise ProfileError("Markdown agent profile frontmatter must be an object.")
    body = match.group(2).lstrip("\n")
    role = value.setdefault("spec", {}).setdefault("role", {})
    if body.strip() and role.get("instructions"):
        raise ProfileError("Role instructions cannot appear in both frontmatter and body.")
    if body.strip():
        # Same normalization as the reference library (OAP SPEC 2.1), so digests agree.
        role["instructions"] = body.rstrip() + "\n"
    return value


def _contained(root: Path, path: Path) -> None:
    try:
        path.resolve(strict=True).relative_to(root)
    except (OSError, ValueError) as error:
        raise ProfileError(f"Agent profile escapes discovery root: {path}") from error


def _reject_aliases(text: str) -> None:
    if any(isinstance(event, yaml.events.AliasEvent) for event in yaml.parse(text)):
        raise ProfileError("Agent profiles cannot contain YAML aliases.")


def _safe_load(text: str) -> Any:
    loader = _StringSafeLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _unique_json_object(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ProfileError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result
