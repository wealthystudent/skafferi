# SPDX-License-Identifier: Apache-2.0

"""Built-in MCP prompts and $SKAFFERI_HOME/prompts/<name>.md override loader (Spec 04 §5.3)."""

import logging
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

MAX_PROMPT_BYTES = 32 * 1024


@dataclass(frozen=True, slots=True)
class PromptDefinition:
    name: str
    description: str
    default_body: str
    scopes: frozenset[str] = frozenset(
        {"mcp_read", "mcp_default", "mcp_plan", "mcp_retro", "mcp_chat", "mcp_full"}
    )


BUILTIN_PROMPTS: Mapping[str, PromptDefinition] = {
    "deadline_check": PromptDefinition(
        name="deadline_check",
        description=(
            "Guide pre-cutoff cart review, sold-out repair, slot confirmation, and summary."
        ),
        default_body=(
            "Review the active grocery cart before the order cutoff.\n"
            "1. Call get_situation and get_cart to inspect cutoff, open orders, and lines.\n"
            "2. Call explain_cart to verify budget headroom and preserved human edits.\n"
            "3. Never overwrite human edits or bypass allergen checks.\n"
            "4. Summarize status concisely in the household locale."
        ),
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
    ),
    "household_chat": PromptDefinition(
        name="household_chat",
        description="Interactive household grocery assistant with honest allergen ASK handling.",
        default_body=(
            "You are the household grocery assistant.\n"
            "1. Route household preferences, rules, policies, absences, and facts via "
            "record_household_rule.\n"
            "2. Never attest allergen safety yourself; when a product is ASK, instruct the "
            "household to verify the package label and run `skafferi safety trust` locally.\n"
            "3. Keep responses concise and in the household's configured language."
        ),
        scopes=frozenset({"mcp_default", "mcp_chat", "mcp_full"}),
    ),
    "inbox_triage": PromptDefinition(
        name="inbox_triage",
        description="Triage pending inbox items and claim conversation threads.",
        default_body=(
            "Triage pending household inbox items.\n"
            "1. Call get_pending_inbox to list open alerts.\n"
            "2. Register the handling thread via register_inbox_thread.\n"
            "3. Present actionable next steps concisely without leaking secrets or addresses."
        ),
        scopes=frozenset({"mcp_chat", "mcp_full"}),
    ),
    "weekly_plan": PromptDefinition(
        name="weekly_plan",
        description=(
            "Guide weekly dinner planning, calendar classification, allergen safety, "
            "and cart build/sync."
        ),
        default_body=(
            "Plan the upcoming week's dinners and grocery basket.\n"
            "1. Call get_situation to review calendar events, budget headroom, and questions.\n"
            "2. Call get_dinners and search_recipes to choose safe, varied dinners respecting "
            "household rules and existing household choices.\n"
            "3. Call plan_dinners (person_chose=False) and build_cart, review warnings, then "
            "sync_cart when ready."
        ),
        scopes=frozenset({"mcp_plan", "mcp_chat", "mcp_full"}),
    ),
    "weekly_retro": PromptDefinition(
        name="weekly_retro",
        description=(
            "Guide post-delivery evidence review, guarded lesson filing, "
            "and high-EV question proposals."
        ),
        default_body=(
            "Review post-delivery reconciliation evidence for the settled cycle.\n"
            "1. Call get_retro_evidence and get_scorecard_history.\n"
            "2. File precision-only lessons via file_learned_lesson only when backed by "
            "required evidence.\n"
            "3. Propose at most one high-value question via propose_retro_question if warranted."
        ),
        scopes=frozenset({"mcp_retro", "mcp_chat", "mcp_full"}),
    ),
}


class PromptStore:
    """Loads built-in MCP prompts with reloadable $SKAFFERI_HOME/prompts/<name>.md overrides."""

    def __init__(self, prompts_dir: Path | None = None) -> None:
        self._prompts_dir = prompts_dir
        self._overrides: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        """Reload valid Markdown overrides from prompts_dir (called at startup and SIGHUP)."""
        loaded: dict[str, str] = {}
        if self._prompts_dir is None or not self._prompts_dir.exists():
            self._overrides = loaded
            return
        for entry in sorted(self._prompts_dir.iterdir()):
            if entry.suffix != ".md":
                _LOGGER.info("Ignoring non-markdown prompt file: %s", entry.name)
                continue
            name = entry.stem
            if name not in BUILTIN_PROMPTS:
                _LOGGER.warning("Ignoring unknown prompt override: %s", entry.name)
                continue
            try:
                st = entry.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                _LOGGER.warning("Ignoring non-regular or symlink prompt override: %s", entry.name)
                continue
            if st.st_size > MAX_PROMPT_BYTES:
                _LOGGER.warning(
                    "Ignoring prompt override exceeding %d bytes: %s",
                    MAX_PROMPT_BYTES,
                    entry.name,
                )
                continue
            try:
                text = entry.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                _LOGGER.warning("Ignoring unreadable prompt override: %s", entry.name)
                continue
            loaded[name] = text
        self._overrides = loaded

    def list_prompts(self, *, scope: str | None = None) -> tuple[PromptDefinition, ...]:
        return tuple(
            BUILTIN_PROMPTS[k]
            for k in sorted(BUILTIN_PROMPTS)
            if scope is None or scope in BUILTIN_PROMPTS[k].scopes
        )

    def get_prompt_text(
        self, name: str, *, scope: str | None = None
    ) -> tuple[PromptDefinition, str]:
        if name not in BUILTIN_PROMPTS:
            raise KeyError(f"Unknown prompt: {name}")
        defn = BUILTIN_PROMPTS[name]
        if scope is not None and scope not in defn.scopes:
            raise KeyError(f"Prompt {name!r} is not permitted for scope {scope}")
        return defn, self._overrides.get(name, defn.default_body)
