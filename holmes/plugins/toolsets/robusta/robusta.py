import os
from typing import Optional

from holmes.core.supabase_dal import SupabaseDal
from holmes.core.tools import StaticPrerequisite, Toolset, ToolsetTag


class RobustaToolset(Toolset):
    def __init__(self, dal: Optional[SupabaseDal]):
        dal_prereq = StaticPrerequisite(
            enabled=True if dal else False,
            disabled_reason="Integration with Robusta cloud is disabled",
        )
        if dal:
            dal_prereq = StaticPrerequisite(
                enabled=dal.enabled, disabled_reason="Data access layer is disabled"
            )

        # fetch_finding_by_id, fetch_resource_issues_metadata,
        # fetch_configuration_changes_metadata and fetch_resource_recommendation
        # are no longer defined here: they are
        # served by the Robusta platform MCP server (relay's platform-mcp app)
        # and discovered through the robusta_platform_mcp toolset, which
        # enforces per-user cluster RBAC server-side. The LLM instructions for
        # them remain in robusta_instructions.jinja2 below.
        super().__init__(
            icon_url="https://cdn.prod.website-files.com/633e9bac8f71dfb7a8e4c9a6/646be7710db810b14133bdb5_logo.svg",
            description="Fetches detailed data about Robusta findings (alerts and configuration changes)",
            docs_url="https://holmesgpt.dev/latest/data-sources/builtin-toolsets/robusta/",
            name="robusta",
            prerequisites=[dal_prereq],
            tools=[],
            tags=[
                ToolsetTag.CORE,
            ],
        )
        template_file_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "robusta_instructions.jinja2")
        )
        self._load_llm_instructions(jinja_template=f"file://{template_file_path}")
